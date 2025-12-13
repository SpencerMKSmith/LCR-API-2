#!/usr/bin/env python3

import re
import json
import logging
import requests
import time

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as ec
from webdriver_manager.chrome import ChromeDriverManager

CHROME_OPTIONS = webdriver.ChromeOptions()
CHROME_OPTIONS.add_argument("--headless")
CHROME_OPTIONS.add_argument("--no-sandbox")
CHROME_OPTIONS.add_argument("--disable-dev-shm-usage")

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


class API:
    def __init__(self, username, password, unit_number, beta=False):
        # create Chrome only when API is instantiated
        service = Service(ChromeDriverManager().install())
        self.driver = webdriver.Chrome(service=service, options=CHROME_OPTIONS)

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

    def _make_get_request(self, request):
        if self.beta:
            request['cookies'] = {'clerk-resources-beta-terms': '4.1',
                                  'clerk-resources-beta-eula': '4.2'}

        response = self.session.get(**request)
        response.raise_for_status()  # break on any non 200 status
        return response
    
    def _make_post_request(self, request):
        if self.beta:
            request['cookies'] = {'clerk-resources-beta-terms': '4.1',
                                  'clerk-resources-beta-eula': '4.2'}

        response = self.session.post(**request)
        response.raise_for_status()
        return response

    def birthday_list(self, month, months=1):
        self.apply_cookies(self.cookies)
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

        result = self._make_get_request(request)
        return result.json()

    def members_moved_in(self, months):
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting members moved in")
        request = {
            'url': 'https://{}/api/report/members-moved-in/unit/{}/{}'.format(
                LCR_DOMAIN,
                self.unit_number,
                months
            ),
            'params': {'lang': 'eng'}
        }

        result = self._make_get_request(request)
        return result.json()


    def members_moved_out(self, months):
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting members moved out")
        request = {
            'url': 'https://{}/api/report/members-moved-out/unit/{}/{}'.format(
                LCR_DOMAIN,
                self.unit_number,
                    months
            ),
            'params': {'lang': 'eng'}
        }

        result = self._make_get_request(request)
        return result.json()


    def member_list(self):
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting member list")
        request = {
            'url': 'https://{}/api/umlu/report/member-list'.format(LCR_DOMAIN),
            'params': {
                'lang': 'eng',
                'unitNumber': self.unit_number
            }
        }

        result = self._make_get_request(request)
        return result.json()
    

    def member_profile(self, member_id):
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting member profile")
        request = {
            'url': 'https://{}/api/records/member-profile/service/{}'.format(LCR_DOMAIN, member_id),
            'params': {'lang': 'eng'}
        }

        result = self._make_get_request(request)
        return result.json()


    def individual_photo(self, member_id):
        """
        member_id is not the same as Mrn
        """
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting photo for {}".format(member_id))
        request = {
            'url': 'https://{}/api/avatar/{}/MEDIUM'.format(LCR_DOMAIN, member_id),
            'params': {
                'lang': 'eng',
                'status': 'APPROVED'
            }
        }

        result = self._make_get_request(request)
        scdn_url = result.json()['tokenUrl']
        return self._make_get_request({'url': scdn_url}).content


    def callings(self):
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting callings for all organizations")
        request = {
            'url': 'https://{}/api/orgs/sub-orgs-with-callings'.format(LCR_DOMAIN),
            'params': {'lang': 'eng'}
        }

        result = self._make_get_request(request)
        return result.json()


    def members_with_callings_list(self):
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting callings for all organizations")
        request = {
            'url': 'https://{}/api/report/members-with-callings'.format(LCR_DOMAIN),
            'params': {'lang': 'eng'}
        }

        result = self._make_get_request(request)
        return result.json()


    def ministering(self):
        """
        API parameters known to be accepted are lang type unitNumber and quarter.
        """
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting ministering data")
        request = {
            'url': 'https://{}/api/umlu/v1/ministering/data-full'.format(LCR_DOMAIN),
            'params': {
                'lang': 'eng',
                'unitNumber': self.unit_number,
                'type': 'ALL'
            }
        }

        result = self._make_get_request(request)
        return result.json()


    def access_table(self):
        """
        Once the users role id is known this table could be checked to selectively enable or disable methods for API endpoints.
        """
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting info for data access")
        request = {
            'url': 'https://{}/api/access-table'.format(LCR_DOMAIN),
            'params': {'lang': 'eng'}
        }

        result = self._make_get_request(request)
        return result.json()


    def recommend_status(self):
        """
        Obtain member information on recommend status
        """
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting recommend status")
        request = {
            'url': 'https://{}/api/recommend/recommend-status'.format(LCR_DOMAIN),
            'params': {
                'lang': 'eng',
                'unitNumber': self.unit_number
            }
        }
        result = self._make_get_request(request)
        return result.json()
    

    def unit_details(self, unit_number):
        self.apply_cookies(self.cookies)
        _LOGGER.info("Getting unit details")
        request = {
            'url': 'https://{}/api/cdol/details/unit/{}'.format(LCR_DOMAIN, unit_number),
            'params': {'lang': 'eng'}
        }
        result = self._make_get_request(request)
        return result.json()
    

    def accessible_units(self):
        self.apply_cookies(self.ffe_cookies)
        _LOGGER.info("Getting accessible units")
        request = {
            'url': 'https://{}/api/accessible-units'.format(FFE_DOMAIN),
        }
        result = self._make_get_request(request)
        return result.json()
    
    
    def financial_statement(self, internal_account_id, from_date, to_date):
        self.apply_cookies(self.ffe_cookies)
        graphql_body = {"operationName":"internalTransactionDetailLinesByPostedDate","variables":{"criteria":{"internalAccountIds":[internal_account_id],"postedDateFrom":from_date,"postedDateTo":to_date,"adjustmentCodes":["ACTIVE"],"donationBatchCodes":["ACTIVE"]}},"query":"query internalTransactionDetailLinesByPostedDate($criteria: IntTransDetailLineCriteria!) {\n  internalTransactionDetailLinesByPostedDate(criteria: $criteria) {\n    id\n    postedDate\n    donationSlipLine {\n      id\n      slip {\n        id\n        amount\n        donor {\n          id\n          membershipId\n          names {\n            localUnitDisplayName\n            __typename\n          }\n          birthDate\n          __typename\n        }\n        donation {\n          id\n          date\n          __typename\n        }\n        __typename\n      }\n      __typename\n    }\n    internalAccount {\n      id\n      bus {\n        id\n        currency {\n          id\n          isoCode\n          __typename\n        }\n        __typename\n      }\n      org {\n        id\n        __typename\n      }\n      financialTransactionMethods {\n        id\n        financialTransactionMethod {\n          id\n          financialTransactionType\n          financialTransactionTypeId\n          transactionMethodDescriptionId\n          financialTransactionMethodFinancialInstruments {\n            id\n            financialInstrument {\n              id\n              type\n              typeId\n              __typename\n            }\n            __typename\n          }\n          __typename\n        }\n        __typename\n      }\n      __typename\n    }\n    category {\n      id\n      sortOrder\n      __typename\n    }\n    subcategory {\n      id\n      sortOrder\n      name\n      category {\n        id\n        sortOrder\n        name\n        __typename\n      }\n      __typename\n    }\n    unitSubcategory {\n      id\n      name\n      __typename\n    }\n    amount\n    donationBatch {\n      id\n      date\n      status\n      source\n      submittedBy\n      submittedDate\n      approvedRejectedBy\n      approvedRejectedDate\n      __typename\n    }\n    __typename\n  }\n}\n"}

        _LOGGER.info("Getting financial statement")
        request = {
            'url': 'https://{}/api/graphql'.format(FFE_DOMAIN),
            'json': graphql_body
        }
        result = self._make_post_request(request)
        return result.json()
    

    def financial_participant_list(self, orgId):
        self.apply_cookies(self.ffe_cookies)
        graphql_body = {"operationName":"participants","variables":{"criteria":{"orgIds":[orgId],"status":"ACTIVE"}},"query":"query participants($criteria: ParticipantCriteria!) {\n  participants(criteria: $criteria, maxResults: 10000) {\n    results {\n      id\n      birthDate\n      gender\n      membershipId\n      isMember\n      isDonor\n      isPayee\n      isRecipient\n      taxId\n      address {\n        composed\n        __typename\n      }\n      emailAddress\n      names {\n        localUnitDisplayName\n        __typename\n      }\n      org {\n        id\n        name\n        localName1\n        parent {\n          id\n          __typename\n        }\n        __typename\n      }\n      __typename\n    }\n    __typename\n  }\n}\n"}

        _LOGGER.info("Getting financial participant list")
        request = {
            'url': 'https://{}/api/graphql'.format(FFE_DOMAIN),
            'json': graphql_body
        }
        result = self._make_post_request(request)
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

new_lcr = API("spencermksmith", "6computers", 167371)