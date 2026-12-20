"""Configured Django backend that supplies native templates a scoped config.

No Sentry template, renderer or imported function is replaced. Django's normal
engine still resolves, compiles and renders every template, including parents
and includes; this backend only copies one view-provided context value.
"""

from django.template.backends.django import DjangoTemplates

from .frontend_config import adapt_client_config


class _Template:
    def __init__(self, native):
        self._native = native

    def __getattr__(self, name):
        return getattr(self._native, name)

    def render(self, context=None, request=None):
        if context is not None and "react_config" in context:
            native_config = context["react_config"]
            config = adapt_client_config(native_config, request)
            if config is not native_config:
                context = {**context, "react_config": config}
        return self._native.render(context, request)


class StoopwatchDjangoTemplates(DjangoTemplates):
    def get_template(self, template_name):
        return _Template(super().get_template(template_name))

    def from_string(self, template_code):
        return _Template(super().from_string(template_code))
