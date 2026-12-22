"""NWS Connect Proxy service simulating behaviors of NWS Connect core services"""

# ----------------------------------------------------------------------------------
# Created on Fri Apr 07 2023
#
# Copyright (c) 2023 Colorado State University. All rights reserved.             (1)
#
# Contributors:
#     Paul Hamer (1)
#     Mackenzie Grimes (1)
#
# ----------------------------------------------------------------------------------
import os
from datetime import datetime, UTC
from argparse import ArgumentParser, Namespace

from dateutil.parser import parse as dt_parse, ParserError
from flask import Flask, Response, request, jsonify

from src.vulnerability_store import VulnerabilityStore
from src.user_store import UserStore
from src.utils import to_iso, strtobool

# constants
# GSL_KEY = "8209c979-e3de-402e-a1f5-556d650ab889"
AUTH_PATH = "/auth/realms/nws-connect-core/protocol/openid-connect/token"


# pylint: disable=too-few-public-methods
class HealthRoute:
    """Handle requests to /health endpoint"""

    def __init__(self):
        self._app_start_time = datetime.now(UTC)

    def handler(self):
        """Logic for requests to /health"""
        uptime = datetime.now(UTC) - self._app_start_time
        return (
            jsonify({"startedAt": to_iso(self._app_start_time), "uptime": uptime.total_seconds()}),
            200,
        )


class AuthenticationRoute:
    """Handle requests to /oauth endpoint"""

    def __init__(self):
        self._user_store = UserStore()

    def token(self):
        """Generate a fake JWT token and return to simulate /token OAauth server behavior"""
        response = {
            "access_token": "eyJFakeJWTToken",
            "expires_in": 300,
            "token_type": "Bearer",
            "not-before-policy": 0,
            "scope": "profile email",
        }
        return jsonify(response), 200

    def user(self):
        """Return a fake logged-in user to simulate NOAA SSO behavior"""
        cookie_header: str = request.headers.get("Cookie", "")
        # parse cookie header to extract JSESSIONID, if it exists
        cookies = self._read_cookies(cookie_header)
        session_id = cookies.get("JSESSIONID")

        if request.method == "GET":
            user = self._user_store.get_user(session_id)
            return jsonify(user), 200

        # handle POST request with json body
        body: dict = request.json
        new_settings = body.get("settings")
        new_office_id = body.get("activeOfficeId")

        updated_user = self._user_store.update_user_settings(
            session_id, new_office_id, new_settings
        )
        return jsonify(updated_user), 200

    def logout(self):
        """Logout a logged-in user (simulated NOAA SSO behavior)"""
        cookie_header: str = request.headers.get("Cookie", "")
        # parse cookie header to extract JSESSIONID, if it exists
        cookies = self._read_cookies(cookie_header)
        session_id = cookies.get("JSESSIONID")

        # ignore return from store; we don't care about failures because nothing is real
        self._user_store.delete_user(session_id)
        return {}, 200

    def _read_cookies(self, cookie_header: str) -> dict[str, str]:
        if cookie_header == "":
            return {}  # empty string, no cookies, nothing to do

        cookies = {}
        # cookies should be semi-colon separate string of key=value pattern
        for cookie in cookie_header.split(";"):
            if "=" not in cookie:
                continue  # likely empty string
            key, val = cookie.split("=", maxsplit=2)
            cookies[key.strip()] = val.strip()

        return cookies


class VulnerabilitiesRoute:
    """Handle requests to /vulnerabilities endpoint"""

    def __init__(self, base_dir: str):
        self._profile_store = VulnerabilityStore(base_dir)

    def documents(self):
        """Logic for any HTTP request to /vulnerabilities."""
        if request.method == "POST":
            return self._handle_create()

        # otherwise, must be 'GET' operation
        office = request.args.get("officeId")
        is_active = request.args.get("isActive")
        is_active = strtobool(is_active) if is_active is not None else None

        time_min = request.args.get("timeMin")
        time_max = request.args.get("timeMax")
        try:
            time_min = dt_parse(time_min) if time_min else None
            time_max = dt_parse(time_max) if time_max else None
        except ParserError as exc:
            cause = f"timeMin/timeMax query params must be ISO-8601 strings. {str(exc)}"
            return (jsonify({"errors": [cause]}), 400)

        profiles = self._profile_store.get_all(
            office=office, is_active=is_active, time_min=time_min, time_max=time_max
        )
        return jsonify(profiles), 200

    def document(self, profile_id: str):
        """Logic for HTTP requests to /vulnerabilities/:profile_id"""
        if request.method == "DELETE":
            return self._handle_delete(profile_id)

        if request.method == "PATCH":
            return self._handle_update(profile_id)

        # otherwise, must be 'GET' operation
        if profile := self._profile_store.get(profile_id):
            return jsonify(profile), 200

        return jsonify({"message": f"Profile {profile_id} not found"}), 404

    def _handle_create(self) -> Response:
        """Logic for POST requests to /vulnerabilities. Returns Response with status_code: 201 on
        success, 400 otherwise."""
        profile_data: dict = request.json

        saved_profile = self._profile_store.save(profile_data)
        if not saved_profile:
            return jsonify({"message": "Error creating profile, may be malformed"}), 400

        return jsonify(saved_profile), 201

    def _handle_delete(self, profile_id: str) -> Response:
        """Logic for DELETE requests to /vulnerabilities/:id.
        Returns Response with status_code: 204 on success, 404 otherwise.
        """
        is_deleted = self._profile_store.delete(profile_id)
        if not is_deleted:
            return jsonify({"message": f"Profile {profile_id} not found"}), 404

        return jsonify({"message": f"Profile {profile_id} deleted"}), 204

    def _handle_update(self, profile_id: str) -> Response:
        if not request.data:
            return jsonify({"message": "PUT requires request body"}), 400

        request_body: dict = request.json
        try:
            updated_profile = self._profile_store.update(profile_id, request_body)
        except FileNotFoundError:
            return jsonify({"message": f"Profile {profile_id} not found"}), 404

        if not updated_profile:
            return jsonify({"message": "Internal Server Error"}), 500

        return jsonify(updated_profile), 200


class AppWrapper:
    """Web server class wrapping Flask operations"""

    def __init__(self, base_dir: str):
        """Build Flask app instance, mapping handler to each endpoint"""
        self.app = Flask(__name__, static_folder=None)  # no need for a static folder
        # self.app.config["GSL_KEY"] = GSL_KEY

        health_route = HealthRoute()
        auth_route = AuthenticationRoute()
        vulnerabilities_route = VulnerabilitiesRoute(base_dir)

        self.app.add_url_rule("/health", "health", view_func=health_route.handler, methods=["GET"])
        # hard-code /token path of whatever openid framework NWS Connect uses
        self.app.add_url_rule(AUTH_PATH, "token", view_func=auth_route.token, methods=["POST"])
        # the paths to Vulnerabilities and Users APIs are nested under `/api/v1/...`
        base_url = "/api/v1"
        self.app.add_url_rule(
            f"{base_url}/users/nws-users/me",
            "user",
            view_func=auth_route.user,
            methods=["GET", "PATCH"],
        )
        self.app.add_url_rule(
            f"{base_url}/session/logout", "logout", view_func=auth_route.logout, methods=["POST"]
        )
        self.app.add_url_rule(
            f"{base_url}/vulnerabilities",
            "vulnerabilities",
            view_func=vulnerabilities_route.documents,
            methods=["GET", "POST"],
        )
        self.app.add_url_rule(
            f"{base_url}/vulnerabilities/<profile_id>",
            "vulnerability",
            view_func=vulnerabilities_route.document,
            methods=["GET", "PATCH", "DELETE"],
        )

        # catch all uncaught errors, return generic JSON (instead of Flask text/html default)
        self.app.register_error_handler(500, self._generic_error)

    def run(self, **kwargs):
        """Start up web server"""
        self.app.run(**kwargs)

    def _generic_error(self, exc: Exception) -> Response:
        self.app.logger.error("Uncaught exception: (%s) %s", type(exc), exc)
        return jsonify({"Error": "Internal server error"}), 500


def create_app(args: Namespace = None) -> Flask:
    """Create a Flask instance"""
    base_dir = args.base_dir
    return AppWrapper(base_dir).app


if __name__ == "__main__":  # pragma: no cover
    parser = ArgumentParser()
    parser.add_argument(
        "--port",
        dest="port",
        default=5000,
        type=int,
        help="The port the web server will listen on.",
    )
    parser.add_argument(
        "--base_dir",
        dest="base_dir",
        required=True,
        help="The base directory where Support Profile JSONs will be read/written",
    )

    _args = parser.parse_args()

    app = create_app(_args)
    # host=0.0.0.0 is required for flask to work properly in docker and k8s env
    app.run(host="0.0.0.0", port=_args.port)

elif "gunicorn" in os.getenv("SERVER_SOFTWARE", default=""):  # pragma: no cover
    # default to current directory
    _base_dir = os.getenv("BASE_DIR", os.getcwd())
    app = AppWrapper(_base_dir).app
