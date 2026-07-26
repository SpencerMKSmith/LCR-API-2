#!/usr/bin/env python3

import re
import json
import logging
import requests
import time
import tempfile

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as ec

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
import os

_LOGGER = logging.getLogger(__name__)
HOST = "churchofjesuschrist.org"
BETA_HOST = f"beta.{HOST}"
LCR_DOMAIN = f"lcr.{HOST}"
TIMEOUT = 10

if _LOGGER.getEffectiveLevel() <= logging.DEBUG:
    import http.client as http_client
    http_client.HTTPConnection.debuglevel = 1


class InvalidCredentialsError(Exception):
    pass


def _parse_rsc_members(body):
    """
    Extract the members array from a React Server Components stream body.

    The /mlt/ member-list server action embeds the roster as a JSON object
    `{"members":[...], ...}` inside one RSC row. Locate that object by its
    marker and brace-match to its close, then json.loads it. Returns a list
    (empty if the marker is not present in this body).
    """
    marker = '{"members":['
    start = body.find(marker)
    if start == -1:
        return []
    depth = 0
    for i in range(start, len(body)):
        char = body[i]
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(body[start:i + 1]).get("members", [])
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

        # Find the "Next" button and click it
        next_button = self.driver.find_element(By.ID, "button-primary")
        next_button.click()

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

        # Wait until the page is loaded
        WebDriverWait(self.driver, TIMEOUT).until(
                ec.presence_of_element_located(
                    (By.CSS_SELECTOR, "platform-header.PFshowHeader")
                    )
                )
        
        time.sleep(5) # Unable to find a better item above to wait on, but the above still needs some of the page to load.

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


    def members_moved_out(self, months):
        _LOGGER.info("Getting members moved out")
        request = {'url': 'https://{}/api/report/members-moved-out/unit/{}/{}'.format(LCR_DOMAIN,
                                                                                                   self.unit_number,
                                                                                                   months),
                   'params': {'lang': 'eng'}}

        result = self._make_request(request)
        return result.json()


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
        return self._capture_rsc_members(f"https://{LCR_DOMAIN}/mlt/records/member-list?lang=eng")

    def _capture_rsc_members(self, url, settle_seconds=12):
        """Navigate to an /mlt/ report page and parse its RSC members array."""
        self.driver.get(url)
        time.sleep(settle_seconds)  # let the server action complete

        candidates = []  # (requestId, url)
        for entry in self.driver.get_log("performance"):
            try:
                msg = json.loads(entry["message"])["message"]
            except Exception:
                continue
            if msg.get("method") == "Network.responseReceived":
                params = msg.get("params", {})
                response = params.get("response", {})
                if "x-component" in (response.get("mimeType") or "") \
                        and "member-list" in response.get("url", ""):
                    candidates.append(params.get("requestId"))

        best = []
        for request_id in candidates:
            try:
                body = self.driver.execute_cdp_cmd(
                    "Network.getResponseBody", {"requestId": request_id}
                ).get("body", "")
            except Exception:
                continue
            members = _parse_rsc_members(body)
            if len(members) > len(best):
                best = members

        if not best:
            raise RuntimeError(
                "Could not capture member-list RSC response. The /mlt/ page "
                "layout or server-action format may have changed."
            )
        _LOGGER.info("Parsed %d members from member-list RSC stream", len(best))
        return best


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


    def members_with_callings_list(self):
        _LOGGER.info("Getting callings for all organizations")
        request = {'url': 'https://{}/api/report/members-with-callings'.format(LCR_DOMAIN),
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
        Obtain member information on recommend status
        """
        _LOGGER.info("Getting recommend status")
        request = {
                'url': 'https://{}/api/recommend/recommend-status'.format(LCR_DOMAIN),
                'params': {
                    'lang': 'eng',
                    'unitNumber': self.unit_number
                    }
                }
        result = self._make_request(request)
        return result.json()


    def temple_recommend(self):
        """
        Obtain member information on temple recommend status

        NOTE: This is replacing the above "recommend_status" which now appears to exclude
              youth recommend status.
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
    def __init__(self, legacyMemberId, fullName, sex, birthdate, callings, recommendStatus):
        self.legacyMemberId = legacyMemberId
        self.fullName = fullName
        self.sex = sex
        self.birthdate = birthdate
        self.callings = callings
        self.recommendStatus = recommendStatus

    def __iter__(self):
        return iter([self.legacyMemberId, self.fullName, self.sex, self.birthdate, self.callings, self.recommendStatus])