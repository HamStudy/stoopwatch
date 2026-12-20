from django.apps import AppConfig


class StoopwatchSentryConfig(AppConfig):
    name = "stoopwatch_sentry"
    verbose_name = "Stoopwatch"

    def ready(self):
        from . import checks  # noqa: F401 -- register normal Django deployment checks
