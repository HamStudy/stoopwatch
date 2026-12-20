"""Load at the end of the existing sentry.conf.py; this is not a replacement."""

# ruff: noqa: F821 -- Sentry settings are provided by the including config.
import os
from pathlib import Path

INSTALLED_APPS = (*INSTALLED_APPS, "stoopwatch_sentry.apps.StoopwatchSentryConfig")
ROOT_URLCONF = "stoopwatch_sentry.urls"
STOOPWATCH_ENABLED = os.environ.get("STOOPWATCH_ENABLED", "true").lower() == "true"
# Stock Sentry renders these configured script URLs with its normal CSP nonce.
# The asset belongs to the shim; no native JavaScript or bootstrap values change.
if STOOPWATCH_ENABLED:
    INJECTED_SCRIPT_ASSETS = [
        *INJECTED_SCRIPT_ASSETS,
        "/stoopwatch/assets/launcher.js?v=0.4.0a1",
    ]
STOOPWATCH_URL = os.environ["STOOPWATCH_URL"]
STOOPWATCH_TIMEOUT = float(os.environ.get("STOOPWATCH_TIMEOUT", "30"))

# Use the existing signing secret if already configured, and configure the same
# value on the Stoopwatch backend. This is not an independent credential rotation.
SEER_API_SHARED_SECRET = os.environ["SEER_API_SHARED_SECRET"]
SEER_AUTOFIX_URL = STOOPWATCH_URL
# Sentry verifies completion callbacks with a separate, rotatable key list.
SEER_RPC_SHARED_SECRET = list(
    dict.fromkeys([*(SEER_RPC_SHARED_SECRET or []), os.environ["SEER_RPC_SHARED_SECRET"]])
)
# Retain existing SCM rotation keys; native Sentry expects lists for these.
SCM_RPC_SHARED_SECRET = list(
    dict.fromkeys(
        [
            *(SCM_RPC_SHARED_SECRET or []),
            os.environ["SCM_RPC_SHARED_SECRET"],
        ]
    )
)
SCM_GIT_GRANT_PUBLIC_KEYS = list(
    dict.fromkeys(
        [
            *SCM_GIT_GRANT_PUBLIC_KEYS,
            Path(os.environ["STOOPWATCH_GIT_PUBLIC_KEY_FILE"]).read_text(),
        ]
    )
)
SENTRY_VIEWER_CONTEXT_ENABLED = True
SENTRY_FEATURES["organizations:scm-git-endpoint"] = True
# Hunch implements the native step-by-step investigation/proposed-fix protocol.
# Hosted single-run coding and SaaS billing protocols are separate capabilities.
SENTRY_FEATURES["organizations:autofix-single-run"] = False
SENTRY_FEATURES["organizations:token-billed-seer-enabled"] = False
SENTRY_FEATURES["organizations:seer-credit-checks"] = False
