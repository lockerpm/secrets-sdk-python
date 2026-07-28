import logging
import os
import socket
import traceback


class Logger:
    def __init__(self, log_level=None):
        format_string = "%(asctime)s {hostname} %(levelname)s %(message)s".format(
            **{"hostname": self._get_hostname()}
        )
        format_log = logging.Formatter(format_string)

        self._log_level = self._set_level_log(log_level=log_level)
        self.locker_logger = logging.getLogger("locker")
        stream_handler = next(
            (
                handler
                for handler in self.locker_logger.handlers
                if getattr(handler, "_locker_sdk_handler", False)
            ),
            None,
        )
        if stream_handler is None:
            stream_handler = logging.StreamHandler()
            stream_handler._locker_sdk_handler = True  # type: ignore[attr-defined]
            self.locker_logger.addHandler(stream_handler)
        stream_handler.setFormatter(format_log)

    @staticmethod
    def _get_hostname():
        return socket.gethostname()

    @staticmethod
    def _set_level_log(log_level):
        _map_level_log = {
            "debug": logging.DEBUG,
            "info": logging.INFO,
            "warning": logging.WARNING,
            "error": logging.ERROR,
        }
        if log_level in _map_level_log.keys():
            return _map_level_log[log_level]
        configured = os.environ.get("LOCKER_LOG")
        if configured in _map_level_log:
            return _map_level_log[configured]
        else:
            return logging.NOTSET

    def debug(self, msg):
        self.locker_logger.setLevel(self._log_level)
        self.locker_logger.debug(msg)

    def info(self, msg):
        self.locker_logger.setLevel(self._log_level)
        self.locker_logger.info(msg)

    def warning(self, msg):
        self.locker_logger.setLevel(self._log_level)
        self.locker_logger.warning(msg)

    def error(self, trace=None):
        self.locker_logger.setLevel(self._log_level)
        if trace is None:
            tb = traceback.format_exc()
            trace = "Something was wrong" if tb is None else tb
        self.locker_logger.error(trace)
