"""Auth settings surface: safe defaults (auth off, nothing configured)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from gw2mcp.common.settings import Settings


def test_auth_defaults_are_off_and_empty():
    s = Settings(_env_file=None)
    assert s.mcp_auth_enabled is False
    assert s.workos_client_id == ""
    assert s.workos_api_key == ""
    assert s.authkit_domain == ""
    assert s.public_base_url == ""
    assert s.link_signing_key == ""
    assert s.gw2_key_encryption_key == ""
    assert s.link_state_ttl_s == 600.0


def test_tier_limits_defaults():
    s = Settings(_env_file=None)
    # linked > anonymous, and each tier is strictly more permissive
    assert s.rate_limit_user_max < s.rate_limit_tier_linked_max
    assert s.rate_limit_tier_linked_max < s.rate_limit_tier_trusted_max
    assert s.rate_limit_tier_trusted_max < s.rate_limit_tier_admin_max
    assert s.mcp_person_rate_max == 60
    assert s.mcp_person_rate_window_s == 600.0


def test_trace_question_max_chars_at_limit_passes():
    s = Settings(_env_file=None, trace_question_max_chars=2000)
    assert s.trace_question_max_chars == 2000


def test_trace_question_max_chars_over_limit_raises():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, trace_question_max_chars=2001)


def test_trace_error_max_chars_at_limit_passes():
    s = Settings(_env_file=None, trace_error_max_chars=500)
    assert s.trace_error_max_chars == 500


def test_trace_error_max_chars_over_limit_raises():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, trace_error_max_chars=501)
