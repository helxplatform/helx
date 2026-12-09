from django.contrib.auth import logout
from django.contrib import messages
import logging
import time

from appstore.settings import base

logger = logging.getLogger(__name__)

SESSION_IDLE_TIMEOUT =  getattr(base, 'SESSION_IDLE_TIMEOUT', 300)
SESSION_ABSOLUTE_TIMEOUT = getattr(base, 'SESSION_ABSOLUTE_TIMEOUT', 0)

class SessionIdleTimeout:
    """Middleware class to end a session after a period of inactivity, and,
    when SESSION_ABSOLUTE_TIMEOUT is above 0, once that many seconds have
    passed since the session's first authenticated request.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        return response

    def _expire(self, request, detail, message):
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            ip_address = x_forwarded_for.split(',')[0].strip()
        else:
            ip_address = request.META.get('REMOTE_ADDR', 'unknown')

        logger.warning(
            f"Session expired: username={request.user.username} {detail} "
            f"ip={ip_address} attempted_path={request.path}"
        )

        messages.info(request, message, extra_tags="timeout")
        logout(request)

    def process_view(self, request, view_func, *args, **kwargs):
        if request.user.is_authenticated:
            current_datetime = int(time.time())
            username = request.user.username

            # Stamped once per session; logout() flushes it, so a new login starts a new clock.
            # Re-authenticating as the same user without logging out keeps the session, and its clock.
            if 'session_started' not in request.session:
                request.session['session_started'] = current_datetime

            session_age = current_datetime - request.session['session_started']
            if SESSION_ABSOLUTE_TIMEOUT > 0 and session_age > SESSION_ABSOLUTE_TIMEOUT:
                self._expire(
                    request,
                    f"session_age={session_age}s absolute_timeout={SESSION_ABSOLUTE_TIMEOUT}s",
                    "Session has reached its maximum length. Please login to continue.",
                )
                return None

            # Check if session has activity tracking
            if request.session.has_key('last_activity'):
                last_activity = request.session['last_activity']
                idle_time = current_datetime - last_activity

                # Check if session has exceeded idle timeout
                if idle_time > SESSION_IDLE_TIMEOUT:
                    self._expire(
                        request,
                        f"idle_time={idle_time}s timeout_threshold={SESSION_IDLE_TIMEOUT}s",
                        "Session has expired due to prolonged inactivity. Please login to continue.",
                    )
                    return None

                # Session is still valid, update last activity
                request.session['last_activity'] = current_datetime

                # Optionally log session refresh for debugging (can be noisy)
                # Uncomment if you need to debug session activity tracking:
                # logger.debug(f"Session activity updated: username={username} path={request.path}")
            else:
                # First request after login, initialize activity tracking
                request.session['last_activity'] = current_datetime
                logger.debug(f"Session activity tracking initialized for user {username}")

        return None
