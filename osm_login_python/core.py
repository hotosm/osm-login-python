"""Core logic for OSM OAuth."""

import base64
import hashlib
import logging
import secrets
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from itsdangerous import BadSignature, SignatureExpired
from itsdangerous.url_safe import URLSafeSerializer
from requests_oauthlib import OAuth2Session

from . import Login, Token

log = logging.getLogger(__name__)


class Auth:
    """Main class for OSM login."""

    def __init__(self, osm_url, client_id, client_secret, secret_key, login_redirect_uri, scope, pkce=False):
        """Set object params and get OAuth2 session.

        Set pkce=True for public clients (no client_secret).
        """
        # Strip trailing slash so our URL forming works
        if osm_url.endswith("/"):
            osm_url = osm_url.rstrip("/")

        self.osm_url = osm_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.secret_key = secret_key
        self.login_redirect_uri = login_redirect_uri
        self.pkce = pkce
        self.oauth = OAuth2Session(
            client_id,
            redirect_uri=login_redirect_uri,
            scope=scope,
        )

    def login(
        self,
    ) -> dict:
        """Generate login URL from OSM session.

        Provides a login URL using the session created by osm
        client id and redirect uri supplied.

        With pkce enabled, the returned code_verifier must be kept
        (e.g. in the user session) and passed to callback().

        Returns:
            dict: {'login_url': 'URL'}, plus {'code_verifier': 'xxx'} if pkce
        """
        authorize_url = f"{self.osm_url}/oauth2/authorize/"
        if not self.pkce:
            login_url, _ = self.oauth.authorization_url(authorize_url)
            login = Login(login_url=login_url)
            return {"login_url": login.login_url}

        code_verifier = secrets.token_urlsafe(64)
        code_challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).rstrip(b"=").decode()
        login_url, _ = self.oauth.authorization_url(authorize_url, code_challenge=code_challenge, code_challenge_method="S256")
        login = Login(login_url=login_url)
        return {"login_url": login.login_url, "code_verifier": code_verifier}

    def _serialize_encode_data(self, data: Any) -> str:
        """Convert data to a serialized base64 encoded string.

        This encodes the data in a URL safe format using a secret key.
        The data can only be decoded using the secret key.

        Args:
            data(Any): String or JSON data to be serialized.

        Returns:
            encoded_data(str): The serialized and base64 encoded data.
        """
        serializer = URLSafeSerializer(self.secret_key)
        serialized_data = serializer.dumps(data)
        # NOTE here the serialized data is (further) base64 encoded
        encoded_data = base64.b64encode(bytes(serialized_data, "utf-8")).decode("utf-8")
        return encoded_data

    def callback(self, callback_url: str, code_verifier: Optional[str] = None) -> dict:
        """Performs token exchange between OSM and the callback website.

        The returned data will be individually serialized and encoded, so it can
        only be used from within the same module.

        The returned dictionary / JSON will contain:
        - `user_data`, containing OSM user details.
        - `oauth_token`, containing the OSM OAuth token for API calls.

        To use these values, we must run them through the `deserialize_data`
        function to deserialize and decode the data using the `secret_key`
        variable set.

        NOTE 'oauth_token' should not be stored in a frontend and can be discarded
        if not required. It could, however, be stored in a secure httpOnly cookie
        in the frontend if required, for subsequent API calls.

        Args:
            callback_url(str): Absolute URL should be passed which
                is returned from login_redirect_uri.
            code_verifier(str): The code_verifier from login(), if pkce enabled.

        Returns:
            dict: The encoded user details and encoded OSM access token.
        """
        token_url = f"{self.osm_url}/oauth2/token"

        code = parse_qs(urlparse(callback_url).query).get("code", [None])[0]
        if not code:
            raise ValueError("Authorization callback missing code")

        data = {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "code": code,
            "redirect_uri": self.login_redirect_uri,
        }
        if code_verifier:
            data["code_verifier"] = code_verifier

        token_resp = httpx.post(
            token_url,
            data=data,
            headers={"Accept": "application/json"},
            timeout=20.0,
        )
        if token_resp.status_code != 200:
            raise ValueError(f"Token exchange failed: {token_resp.status_code}")
        token = token_resp.json()

        # NOTE this is the actual token for the OSM API
        osm_access_token = token.get("access_token")

        user_api_url = f"{self.osm_url}/api/0.6/user/details.json"
        # NOTE the osm token is included automatically in requests from self.oauth
        self.oauth.token = token
        resp = self.oauth.get(user_api_url)
        if resp.status_code != 200:
            raise ValueError("Invalid response from OSM")
        data = resp.json().get("user")
        user_data = {
            "id": data.get("id"),
            "username": data.get("display_name"),
            "img_url": data.get("img").get("href") if data.get("img") else None,
        }

        encoded_user_data = self._serialize_encode_data(user_data)
        encoded_osm_token = self._serialize_encode_data(osm_access_token)

        # The actual response from this endpoint {"user_data": xxx, "oauth_token": xxx}
        token = Token(user_data=encoded_user_data, oauth_token=encoded_osm_token)
        return {"user_data": token.user_data, "oauth_token": token.oauth_token}

    def deserialize_data(self, data: str) -> dict:
        """Returns the userdata as JSON from access token.

        Can be used for login required decorator or to check
        the access token provided.

        Args:
            data(str): The user_data or oauth_token from Auth.callback()

        Returns:
            deserialized_data(dict): A deserialized JSON data.
        """
        deserializer = URLSafeSerializer(self.secret_key)

        try:
            decoded_data = base64.b64decode(data)
        except Exception as e:
            log.error(e)
            log.error(f"Could not decode token: {data}")
            raise ValueError("Could not decode token") from e

        try:
            deserialized_data = deserializer.loads(decoded_data)
        except (SignatureExpired, BadSignature) as e:
            log.error(e)
            raise ValueError("Auth token is invalid or expired") from e

        return deserialized_data
