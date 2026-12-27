#!/usr/bin/env python3

import re
import json
import logging
import requests
import time
import tempfile

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as ec

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
import os

_LOGGER = logging.getLogger(__name__)
HOST = "churchofjesuschrist.org"
BETA_HOST = f"beta.{HOST}"
LCR_DOMAIN = f"lcr.{HOST}"
TIMEOUT = int(os.environ.get("LCR_TIMEOUT", "10"))  # seconds; raise for slow/emulated hosts

if _LOGGER.getEffectiveLevel() <= logging.DEBUG:
    import http.client as http_client
    http_client.HTTPConnection.debuglevel = 1


class InvalidCredentialsError(Exception):
    pass


def _parse_rsc_object(body, marker, key):
    """
    Extract a JSON object embedded in a React Server Components stream body.

    /mlt/ server actions embed report data as a JSON object inside one RSC row,
    e.g. `{"members":[...]}` or `"listOfPersons":{...}`. Locate the object by
    ``marker`` (parsing begins at the last ``{`` in the marker), brace-match to
    its close, and json.loads it.

    If ``key`` is given, return ``obj[key]`` (empty list when absent); otherwise
    return the whole object (None when absent/unparseable).
    """
    idx = body.find(marker)
    if idx == -1:
        return [] if key else None
    start = idx + marker.rindex('{')
    depth = 0
    for i in range(start, len(body)):
        char = body[i]
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(body[start:i + 1])
                except ValueError:
                    return [] if key else None
                return obj.get(key, []) if key else obj
    return [] if key else None


def _parse_rsc_array(body, marker='[{"uuid"'):
    """
    Extract a JSON array embedded in a React Server Components stream body.

    Some /mlt/ server actions (e.g. members-moved-out) return the report as a
    bare JSON array in an RSC row, e.g. ``1:[{"uuid":...},...]``. Locate the
    array by ``marker`` (parsing begins at the ``[`` in the marker), bracket-
    match to its close (ignoring brackets inside strings), and json.loads it.
    Returns ``[]`` when the marker is absent or the slice will not parse.
    """
    idx = body.find(marker)
    if idx == -1:
        return []
    start = idx + marker.index('[')
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(body)):
        char = body[i]
        if in_str:
            if esc:
                esc = False
            elif char == '\\':
                esc = True
            elif char == '"':
                in_str = False
            continue
        if char == '"':
            in_str = True
        elif char == '[':
            depth += 1
        elif char == ']':
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(body[start:i + 1])
                except ValueError:
                    return []
    return []


def get_chromedriver_path():
    """
    Resolve the chromedriver binary.

    Order of preference:
      1. CHROMEDRIVER_PATH env var (explicit override, set in the Docker image)
      2. /usr/local/bin/chromedriver (where the Lambda/Docker image installs it)
      3. /usr/bin/chromedriver (older Docker convention)
      4. bare "chromedriver" -> let Selenium Manager / PATH resolve it (local laptop)
    """
    candidates = [
        os.environ.get("CHROMEDRIVER_PATH"),
        "/usr/local/bin/chromedriver",
        "/usr/bin/chromedriver",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return "chromedriver"


def build_chrome_options():
    """
    Build Chrome options that work both on a local laptop and inside a
    read-only container / AWS Lambda (where only /tmp is writable).
    """
    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--single-process")  # Lambda has limited PIDs/CPUs
    options.add_argument("--disable-setuid-sandbox")

    # The Church login fronts a bot wall ("Sign-in Blocked") that rejects an
    # obviously-automated browser. Present as an ordinary Chrome: drop the
    # "HeadlessChrome" UA token and the automation switches/flags the wall keys
    # on. (navigator.webdriver is masked in API.__init__ via CDP.)
    ua = os.environ.get(
        "LCR_USER_AGENT",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
    )
    options.add_argument(f"--user-agent={ua}")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    # Lambda's filesystem is read-only except /tmp. Point every Chrome
    # working directory at a writable temp location.
    tmp_dir = tempfile.mkdtemp(prefix="chrome-", dir=os.environ.get("TMPDIR", "/tmp"))
    options.add_argument(f"--user-data-dir={os.path.join(tmp_dir, 'user-data')}")
    options.add_argument(f"--data-path={os.path.join(tmp_dir, 'data')}")
    options.add_argument(f"--disk-cache-dir={os.path.join(tmp_dir, 'cache')}")
    options.add_argument(f"--crash-dumps-dir={os.path.join(tmp_dir, 'crash')}")

    # Explicit Chrome binary location when the image tells us where it is.
    chrome_bin = os.environ.get("CHROME_BIN")
    if chrome_bin and os.path.exists(chrome_bin):
        options.binary_location = chrome_bin

    return options


class API:
    def __init__(self, username, password, unit_number, beta=False):
        # create Chrome only when API is instantiated
        service = Service(get_chromedriver_path())
        options = build_chrome_options()
        # Enable performance logging so member_list() can capture the
        # server-action (RSC) response via CDP. See member_list() docstring.
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
        self.driver = webdriver.Chrome(service=service, options=options)
        # Hide the automation tell the Church bot wall checks for.
        try:
            self.driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": "Object.defineProperty(navigator, 'webdriver', "
                           "{get: () => undefined});"},
            )
        except Exception:
            pass

        self.unit_number = unit_number
        self.session = requests.Session()
        self.beta = beta
        self.host = BETA_HOST if beta else HOST

        self._login(username, password)


    def _login(self, user, password):
        _LOGGER.info("Logging in")

        # Navigate to the login page
        self.driver.get(f"https://{LCR_DOMAIN}")

        _LOGGER.info("Entering username")

        # Enter the username
        login_input = WebDriverWait(self.driver, TIMEOUT).until(
                        ec.presence_of_element_located(
                            (By.XPATH, "//input[@autocomplete='username']") # Have to use another field, they keep changing the ID
                            )
                        )
        login_input.send_keys(user)

        # Submit the username. The redesigned (Eden) sign-in page no longer gives
        # the Next button a stable id, so press Enter in the field instead -- that
        # advances to the password step.
        login_input.send_keys(Keys.RETURN)

        _LOGGER.info("Entering password")

         # Enter password
        password_input = WebDriverWait(self.driver, TIMEOUT).until(
                ec.presence_of_element_located(
                        (By.CSS_SELECTOR, "input#password-input")  # or input.eden-form-part-input__control
                    )
                )
        password_input.send_keys(password)
        
        # Find the "Verify" button and click it
        verify_password_button = self.driver.find_element(By.ID, "button-primary")
        verify_password_button.click()

        # Wait for the OAuth round-trip to finish, i.e. the browser is redirected
        # off the identity provider (id.churchofjesuschrist.org) back onto LCR.
        # The old dashboard marker (platform-header.PFshowHeader) was removed in a
        # redesign; this URL signal is language- and layout-independent.
        WebDriverWait(self.driver, TIMEOUT).until(
                lambda drv: drv.current_url.startswith(f"https://{LCR_DOMAIN}")
                and "id.churchofjesuschrist.org" not in drv.current_url
                )

        time.sleep(5)  # let the landing page settle so all auth cookies are set

        _LOGGER.info("Successfully logged in, getting cookies")

        # Get authState parameter.  Copy all cookies from the session rather than looking for a specific one.
        cookies = self.driver.get_cookies()
        for cookie in cookies:
            self.session.cookies.set(cookie['name'], cookie['value'])

        # NOTE: the browser is intentionally kept alive after login. Some reports
        # (e.g. member_list) are now served only as server-action (RSC) responses
        # that must be captured from within the authenticated browser rather than
        # replayed with the requests session. Call close() when finished, or use
        # the API object as a context manager.

    def close(self):
        """Shut down the Selenium browser. Safe to call multiple times."""
        driver = getattr(self, "driver", None)
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
            self.driver = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _make_request(self, request):
        if self.beta:
            request['cookies'] = {'clerk-resources-beta-terms': '4.1',
                                  'clerk-resources-beta-eula': '4.2'}

        response = self.session.get(**request)
        response.raise_for_status()  # break on any non 200 status
        return response

    def birthday_list(self, month, months=1):
        _LOGGER.info("Getting birthday list")
        request = {
                'url': 'https://{}/api/report/birthday-list'.format(
                    LCR_DOMAIN
                    ),
                'params': {
                    'lang': 'eng',
                    'month': month,
                    'months': months
                    }
                }

        result = self._make_request(request)
        return result.json()

    def members_moved_in(self, months):
        _LOGGER.info("Getting members moved in")
        request = {'url': 'https://{}/api/report/members-moved-in/unit/{}/{}'.format(LCR_DOMAIN,
                                                                                                  self.unit_number,
                                                                                                  months),
                   'params': {'lang': 'eng'}}

        result = self._make_request(request)
        return result.json()


    def members_moved_out(self, months=12):
        """
        Return the members-moved-out report (default: trailing 12 months).

        Like member_list, this report moved to the /mlt/ Next.js app and is only
        served as a React Server Components (RSC) stream via a server action --
        the old /api/report/members-moved-out/unit/... REST endpoint now 404s.

        This drives the already-authenticated browser to the report page, reads
        the build-specific server-action id the page itself fired (so it self-
        heals across Church front-end redeploys -- no hard-coded hash), re-
        invokes that action in-page with the requested month range, and parses
        the embedded members array out of the RSC payload.

        Each record carries: ``name`` ("Last, First"), ``uuid``, ``movedOutDate``
        / ``movedOutDateDisplay``, ``newUnitName`` / ``newUnitNumber``,
        ``birthDate`` and ``membershipStatus``.
        """
        _LOGGER.info("Getting members moved out (%s months)", months)
        url = f"https://{LCR_DOMAIN}/mlt/report/members-moved-out?lang=eng"
        self.driver.get(url)
        time.sleep(4)  # let the page fire its own server action

        action_id = self._find_server_action_id("members-moved-out")
        if not action_id:
            raise RuntimeError(
                "Could not find the members-moved-out server-action id. The "
                "/mlt/ page layout or server-action wiring may have changed."
            )

        body = self._invoke_server_action(
            url, action_id, [self.unit_number, str(months), "eng"]
        )
        members = _parse_rsc_array(body, '[{"uuid"')
        _LOGGER.info(
            "Parsed %d members-moved-out record(s) from RSC stream", len(members)
        )
        return members

    def _find_server_action_id(self, path_fragment, max_seconds=30, poll_interval=2):
        """
        Read the build-specific Next.js server-action id (the ``next-action``
        request header) that the current page fired for a request whose URL
        contains ``path_fragment``. Captured from the CDP performance log, which
        the driver enables via ``goog:loggingPrefs``. Returns None if not seen
        within ``max_seconds``.
        """
        waited = 0
        while True:
            for entry in self.driver.get_log("performance"):
                try:
                    msg = json.loads(entry["message"])["message"]
                except Exception:
                    continue
                if msg.get("method") != "Network.requestWillBeSent":
                    continue
                req = msg.get("params", {}).get("request", {})
                if path_fragment not in (req.get("url") or ""):
                    continue
                for name, value in (req.get("headers") or {}).items():
                    if name.lower() == "next-action" and value:
                        return value
            if waited >= max_seconds:
                return None
            time.sleep(poll_interval)
            waited += poll_interval

    def _invoke_server_action(self, url, action_id, args):
        """
        Invoke a Next.js server action from within the authenticated page using
        an in-browser ``fetch`` (so same-origin cookies and Akamai bot cookies
        are sent automatically) and return the raw text/x-component body.
        ``args`` is the server action's positional argument list.
        """
        script = """
            const [url, actionId, body, done] = arguments;
            fetch(url, {
                method: 'POST',
                headers: {
                    'accept': 'text/x-component',
                    'content-type': 'text/plain;charset=UTF-8',
                    'next-action': actionId
                },
                body: body,
                credentials: 'include'
            }).then(r => r.text())
              .then(t => done(t))
              .catch(e => done('ERR:' + e));
        """
        self.driver.set_script_timeout(60)
        result = self.driver.execute_async_script(
            script, url, action_id, json.dumps(args)
        )
        if isinstance(result, str) and result.startswith("ERR:"):
            raise RuntimeError(
                "members-moved-out server action failed: " + result[4:]
            )
        return result or ""


    def member_list(self):
        """
        Return the ward/branch member list.

        As of mid-2026 the Church retired the old REST endpoint
        (/api/umlu/report/member-list now 404s). The member list is now served
        by a Next.js app under /mlt/ as a React Server Components (RSC) stream
        via a server action, not as JSON. There is no REST/JSON alternative.

        This drives the already-authenticated browser to the member-list page,
        captures the text/x-component response via the Chrome DevTools Protocol,
        and parses the embedded members array out of the RSC payload. Because the
        browser fires the request itself, the build-specific server-action hash
        is always current (self-healing across Church front-end redeploys).
        """
        _LOGGER.info("Getting member list")
        marker = '{"members":['
        body = self._capture_rsc(
            f"https://{LCR_DOMAIN}/mlt/records/member-list?lang=eng", marker=marker
        )
        members = _parse_rsc_object(body, marker, "members")
        if not members:
            raise RuntimeError(
                "Could not parse member-list RSC response. The /mlt/ page "
                "layout or server-action format may have changed."
            )
        _LOGGER.info("Parsed %d members from member-list RSC stream", len(members))
        return members

    def members_with_callings_list(self):
        """
        Return the members-with-callings report.

        Like member_list, this report moved to the /mlt/ Next.js app and is only
        available as an RSC stream (the old /api/report/members-with-callings
        now 404s). Returns the parsed ``listOfPersons`` object, which has two
        keys: ``membersWithCallings`` and ``membersWithoutCallings``. Each is a
        dict keyed by display name; every person carries a ``uuid`` (joins to
        member_list uuids) and, for those with callings, a ``callings`` dict
        keyed by calling name (with ``organization``, ``setApartDate``, etc.).
        """
        _LOGGER.info("Getting members with callings")
        marker = '"listOfPersons":{'
        body = self._capture_rsc(
            f"https://{LCR_DOMAIN}/mlt/report/member-callings?lang=eng", marker=marker
        )
        list_of_persons = _parse_rsc_object(body, marker, None)
        if not list_of_persons:
            raise RuntimeError(
                "Could not parse member-callings RSC response. The /mlt/ page "
                "layout or server-action format may have changed."
            )
        return list_of_persons

    def _capture_rsc(self, url, marker=None, settle_seconds=4, max_seconds=90, poll_interval=2):
        """
        Navigate to an /mlt/ report page and return the text/x-component (React
        Server Components) response body that holds the report data, captured via
        the Chrome DevTools Protocol.

        A single page fires several x-component responses: small ones for nav /
        layout chrome plus the (often ~1MB+) data payload. On a slow or
        CPU-constrained host (e.g. AWS Lambda, where headless Chrome gets far
        fewer vCPUs than a laptop) the small bodies finish first while the big
        data stream is still loading -- and CDP ``getResponseBody`` returns
        nothing for a response until it has fully loaded. Selecting "largest body
        so far" therefore races: it can lock onto a finished chrome body before
        the data stream is retrievable.

        To avoid that race, poll the CDP performance log and re-fetch bodies each
        cycle (``get_log`` drains its buffer, so request ids are accumulated
        across polls). When ``marker`` is given, return as soon as a body
        containing it is retrievable -- that is the data payload, and its
        presence is a definitive completion signal. Absent a marker match, keep
        polling until the largest body is stable across two polls, then return it
        (or the best seen once ``max_seconds`` elapses).
        """
        self.driver.get(url)
        time.sleep(settle_seconds)  # initial grace before the first poll

        seen_request_ids = set()
        best_body = ""
        stable_polls = 0
        waited = settle_seconds
        while True:
            # Drain new performance-log entries; remember x-component responses.
            for entry in self.driver.get_log("performance"):
                try:
                    msg = json.loads(entry["message"])["message"]
                except Exception:
                    continue
                if msg.get("method") != "Network.responseReceived":
                    continue
                params = msg.get("params", {})
                if "x-component" in (params.get("response", {}).get("mimeType") or ""):
                    rid = params.get("requestId")
                    if rid:
                        seen_request_ids.add(rid)

            # Re-fetch the body for every x-component response seen so far; a
            # stream only becomes retrievable once it has finished loading.
            prev_best = len(best_body)
            marker_body = None
            for rid in seen_request_ids:
                try:
                    body = self.driver.execute_cdp_cmd(
                        "Network.getResponseBody", {"requestId": rid}
                    ).get("body", "")
                except Exception:
                    continue
                if marker and marker in body:
                    marker_body = body  # the data payload has fully loaded
                if len(body) > len(best_body):
                    best_body = body

            # Definitive hit: the body we actually need is present.
            if marker_body is not None:
                _LOGGER.info(
                    "RSC capture for %s: found marker in a %d-byte body after ~%ds "
                    "(%d x-component response(s) seen)",
                    url, len(marker_body), waited, len(seen_request_ids),
                )
                return marker_body

            if len(best_body) > prev_best:
                stable_polls = 0        # payload still growing
            elif best_body:
                stable_polls += 1       # non-empty and no longer growing

            # Without a marker, stop when the largest body settles. With a marker
            # still unmatched, keep polling until the time ceiling (the data
            # stream may simply not have finished yet).
            if waited >= max_seconds or (marker is None and stable_polls >= 2):
                break

            time.sleep(poll_interval)
            waited += poll_interval

        _LOGGER.info(
            "RSC capture for %s: no marker match; returning largest of %d "
            "x-component response(s), %d bytes, waited ~%ds",
            url, len(seen_request_ids), len(best_body), waited,
        )
        return best_body


    def individual_photo(self, member_id):
        """
        member_id is not the same as Mrn
        """
        _LOGGER.info("Getting photo for {}".format(member_id))
        request = {'url': 'https://{}/individual-photo/{}'.format(LCR_DOMAIN, member_id),
                   'params': {'lang': 'eng',
                              'status': 'APPROVED'}}

        result = self._make_request(request)
        scdn_url = result.json()['tokenUrl']
        return self._make_request({'url': scdn_url}).content


    def callings(self):
        _LOGGER.info("Getting callings for all organizations")
        request = {'url': 'https://{}/api/orgs/sub-orgs-with-callings'.format(LCR_DOMAIN),
                   'params': {'lang': 'eng'}}

        result = self._make_request(request)
        return result.json()


    def ministering(self):
        """
        API parameters known to be accepted are lang type unitNumber and quarter.
        """
        _LOGGER.info("Getting ministering data")
        request = {'url': 'https://{}/api/umlu/v1/ministering/data-full'.format(LCR_DOMAIN),
                   'params': {'lang': 'eng',
                              'unitNumber': self.unit_number}}

        result = self._make_request(request)
        return result.json()


    def access_table(self):
        """
        Once the users role id is known this table could be checked to selectively enable or disable methods for API endpoints.
        """
        _LOGGER.info("Getting info for data access")
        request = {'url': 'https://{}/api/access-table'.format(LCR_DOMAIN),
                   'params': {'lang': 'eng'}}

        result = self._make_request(request)
        return result.json()


    def recommend_status(self):
        """
        Obtain member information on recommend status.

        The old /api/recommend/recommend-status endpoint was retired (now 404s).
        This now delegates to temple_recommend() and returns its ``reportData``
        list (records keyed by ``personUuid``, which joins to member_list uuids).
        """
        _LOGGER.info("Getting recommend status")
        return self.temple_recommend().get("reportData", [])


    def temple_recommend(self):
        """
        Obtain member information on temple recommend status.

        Returns the full report dict. The member records live under
        ``reportData`` (a list); each record has ``personUuid`` (joins to
        member_list uuids), ``statusDisplay``/``statusExtended``, ``typeDisplay``,
        and expiration fields.
        """
        _LOGGER.info("Getting temple recommend status")
        request = {
                'url': 'https://{}/api/temple-recommend/report'.format(LCR_DOMAIN),
                'params': {
                    'lang': 'eng',
                    'unitNumber': self.unit_number
                    }
                }
        result = self._make_request(request)
        return result.json()


class MemberData():
    # memberId holds the member uuid as of the /mlt/ migration (was legacyCmisId).
    def __init__(self, memberId, fullName, sex, birthdate, callings, recommendStatus):
        self.memberId = memberId
        self.fullName = fullName
        self.sex = sex
        self.birthdate = birthdate
        self.callings = callings
        self.recommendStatus = recommendStatus

    def __iter__(self):
        return iter([self.memberId, self.fullName, self.sex, self.birthdate, self.callings, self.recommendStatus])