# SPDX-FileCopyrightText: 2025 Max Mehl <https://mehl.mx>
#
# SPDX-License-Identifier: GPL-3.0-only

"""Home Stream Web Application."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from flask import (
    Flask,
    Response,
    abort,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

if TYPE_CHECKING:
    from werkzeug.exceptions import TooManyRequests
    from werkzeug.wrappers import Response as WerkzeugResponse

from home_stream.forms import LoginForm
from home_stream.helpers import (
    build_file_download_response,
    build_playlist_content,
    build_stream_url,
    compute_session_signature,
    extract_path_components,
    file_type,
    get_stream_token,
    get_version_info,
    list_folder_entries_with_stream_urls,
    load_config,
    read_tvshow_metadata,
    truncate_secret,
    validate_user,
)

from . import __version__


def safe_next_url(target: str | None) -> str:
    """Return `target` if it is a local absolute path, else the index URL."""
    if target:
        parts = urlsplit(target)
        # Browsers treat "\" like "/", so "/\evil.example" would be an off-site redirect
        if (
            target.startswith("/")
            and not target.startswith("//")
            and "\\" not in target
            and not parts.scheme
            and not parts.netloc
        ):
            return target
    return url_for("index")


def create_app(config_path: str, debug: bool = False) -> Flask:
    """Create a Flask application instance."""
    app = Flask(__name__)
    app.debug = debug
    load_config(app, config_path)

    # Warn if the filesystem encoding is not UTF-8 (common in Docker without LANG=C.UTF-8).
    # Non-UTF-8 encoding causes surrogate characters in filenames, breaking template rendering
    # and file downloads.
    fs_encoding = sys.getfilesystemencoding()
    if fs_encoding.lower() not in ("utf-8", "utf8"):
        app.logger.warning(
            "Filesystem encoding is '%s', not UTF-8. "
            "Non-ASCII filenames may cause errors. "
            "Set LANG=C.UTF-8 in your environment (e.g. in Dockerfile).",
            fs_encoding,
        )

    if not app.debug:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
        )

    # Trust headers from reverse proxy (1 layer by default)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    # Secure session cookie config
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE="Lax"
    )

    # Set up rate limiting
    limiter = Limiter(
        get_remote_address,
        app=app,
        default_limits=[app.config.get("RATE_LIMIT_DEFAULT", "")],
        storage_uri=app.config.get("RATE_LIMIT_STORAGE_URI"),
    )
    if app.config.get("RATE_LIMIT_STORAGE_URI") == "memory://" and not app.debug:
        app.logger.warning(
            "Rate limiting is using in-memory storage. Limits may not work with multiple processes."
        )

    # Enable CSRF protection
    CSRFProtect(app)

    init_routes(app, limiter)
    return app


def init_routes(app: Flask, limiter: Limiter) -> None:  # noqa: C901, PLR0915
    """Initialize routes for the Flask application."""

    # Inject variables into templates
    @app.context_processor
    def inject_vars() -> dict:
        return {
            "version_info": get_version_info(),
        }

    def is_authenticated() -> bool:
        """Check if the current session matches a valid user and password hash."""
        username: str = session.get("username", "")
        auth_signature: str = session.get("auth_signature", "")
        users: dict = app.config.get("USERS", {})
        secret: str = app.config["STREAM_SECRET"]

        if username not in users:
            return False

        expected_signature = compute_session_signature(username, users[username], secret)
        return auth_signature == expected_signature

    @app.route("/login", methods=["GET", "POST"])
    @limiter.limit(app.config.get("RATE_LIMIT_LOGIN", ""))
    def login() -> str | WerkzeugResponse:
        form = LoginForm()
        error = None
        if form.validate_on_submit():
            username = form.username.data or ""
            password = form.password.data or ""
            if validate_user(username, password):
                app.logger.info(
                    "Login success for user '%s' from IP %s", username, request.remote_addr
                )
                session.clear()
                session["username"] = username
                session["auth_signature"] = compute_session_signature(
                    username, app.config["USERS"][username], app.config["STREAM_SECRET"]
                )
                return redirect(safe_next_url(request.args.get("next")))

            app.logger.warning(
                "Login failed for user '%s' from IP %s", username, request.remote_addr
            )
            error = "Invalid credentials"
        return render_template("login.html", form=form, error=error)

    @app.route("/logout")
    def logout() -> WerkzeugResponse:
        user = session.get("username")
        if user:
            app.logger.info("User '%s' logged out from IP %s", user, request.remote_addr)
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    def index() -> WerkzeugResponse:
        if not is_authenticated():
            return redirect(url_for("login", next=request.full_path))
        return redirect(url_for("browse", subpath=""))

    @app.route("/browse/", defaults={"subpath": ""})
    @app.route("/browse/<path:subpath>")
    def browse(subpath: str) -> str | WerkzeugResponse:
        if not is_authenticated():
            return redirect(url_for("login", next=request.full_path))

        # Build real and slug paths and breadcrumbs
        parts, real_path, path_context = extract_path_components(subpath)

        if not Path(real_path).is_dir():
            abort(404)

        # Create a list of folders and files
        folders, files = list_folder_entries_with_stream_urls(
            real_path=real_path,
            slug_parts=parts,
            username=session.get("username", ""),
        )

        # Create a tokenised playlist URL
        playlist_stream_url = build_stream_url(
            username=session.get("username", ""),
            token=get_stream_token(session["username"]),
            rel_path=subpath,
        )

        # Folder-level metadata from a tvshow.nfo, if present and enabled
        show_metadata = read_tvshow_metadata(real_path) if app.config.get("SHOW_METADATA") else {}

        return render_template(
            "browse.html",
            slugified_path=path_context["slugified_path"],
            display_path=path_context["current_name"],
            breadcrumb_parts=path_context["breadcrumb_parts"],
            folders=folders,
            files=files,
            playlist_stream_url=playlist_stream_url,
            show_metadata=show_metadata,
        )

    @app.route("/play/<path:subpath>")  # noqa: RET503
    def play(subpath: str) -> str | WerkzeugResponse:
        if not is_authenticated():
            return redirect(url_for("login", next=request.full_path))

        # Extract parts, real path, and context
        parts, real_path, path_context = extract_path_components(subpath)

        username = session.get("username", "")
        token = get_stream_token(username)

        # Case: path is single media file, please it
        if Path(real_path).is_file():
            stream_url = build_stream_url(username, token, "/".join(parts))
            return render_template(
                "play.html",
                slugified_path=path_context["slugified_path"],
                display_path=path_context["current_name"],
                breadcrumb_parts=path_context["breadcrumb_parts"],
                mediatype=file_type(real_path),
                stream_url=stream_url,
                is_playlist=False,
            )

        # Case: path is folder, play all contained media files
        if Path(real_path).is_dir():
            _, files = list_folder_entries_with_stream_urls(
                real_path=real_path,
                slug_parts=parts,
                username=username,
            )
            mediatype = (
                "audio"
                if all(file_type(str(f.get("name", ""))) == "audio" for f in files)
                else "video"
            )

            return render_template(
                "play.html",
                slugified_path=path_context["slugified_path"],
                display_path=path_context["current_name"],
                breadcrumb_parts=path_context["breadcrumb_parts"],
                files=files,
                mediatype=mediatype,
                is_playlist=True,
            )

        abort(404)

    @app.route("/dl-token/<username>/<token>/<path:subpath>")  # noqa: RET503
    def download_token_auth(username: str, token: str, subpath: str) -> Response:
        expected = get_stream_token(username)
        if token != expected:
            app.logger.info(
                "Invalid dl-token for user '%s'. Expected '%s', got '%s'",
                username,
                truncate_secret(expected),
                token,
            )
            abort(403)

        # Build real and slug paths and breadcrumbs
        parts, real_path, _ = extract_path_components(subpath)

        # If the path is a file, send it (download)
        if Path(real_path).is_file():
            return build_file_download_response(real_path)

        # If the path is a folder, create a M3U8 playlist containing all stream URLs of the
        # contained files
        if Path(real_path).is_dir():
            # Create a list of folders and files
            _, files = list_folder_entries_with_stream_urls(
                real_path=real_path,
                slug_parts=parts,
                username=username,
            )

            playlist_content = build_playlist_content(playlist_name=subpath, files=files)

            return Response(
                playlist_content,
                mimetype="audio/mpegurl",
                headers={
                    "Content-Disposition": f"attachment; filename={subpath}.m3u8",
                    "Content-Type": "audio/mpegurl",
                },
            )

        abort(404)

    # ERROR HANDLERS
    @app.errorhandler(429)
    def ratelimit_handler(e: TooManyRequests) -> tuple[str, int]:
        ip = request.remote_addr
        endpoint = request.endpoint
        app.logger.warning("Rate limit exceeded from IP %s on %s: %s", ip, endpoint, e.description)

        # Nice error message for login route
        if endpoint == "login":
            form = LoginForm()
            return (
                render_template(
                    "login.html", error="Too many login attempts. Try again soon.", form=form
                ),
                429,
            )

        # Default response for other rate-limited routes
        return "Too many requests. Please slow down.", 429


def main() -> None:
    """Main entry point for the application."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument(
        "-c", "--config-file", required=True, help="Path to the app's config file (YAML format)"
    )
    parser.add_argument("--host", default="localhost", help="Hostname of the server")
    parser.add_argument("-p", "--port", type=int, default=8000, help="Port of the server")
    parser.add_argument(
        "-vv",
        "--debug",
        action="store_true",
        help="Enable debug mode",
        default=False,
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)

    args = parser.parse_args()

    # Create the app instance with the Flask development server
    app = create_app(config_path=str(Path(args.config_file).resolve()), debug=args.debug)
    app.run(debug=args.debug, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
