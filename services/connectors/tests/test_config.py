import pytest

from pydantic import SecretStr

from src.config import DEFAULT_DEV_API_KEY, Settings, verify_production_secrets


def test_defaults_are_local_and_dev():
    s = Settings()
    assert s.connectors_env == "local"
    assert s.api_key.get_secret_value() == DEFAULT_DEV_API_KEY
    assert s.consumer_keys.get_secret_value() == ""
    assert s.google_credentials_json.get_secret_value() == ""
    assert s.github_token.get_secret_value() == ""
    assert s.max_file_bytes == 25 * 1024 * 1024


def test_max_file_bytes_is_configurable():
    assert Settings(max_file_bytes=1234).max_file_bytes == 1234


def test_max_file_bytes_must_be_positive():
    with pytest.raises(ValueError):
        Settings(max_file_bytes=0)


@pytest.mark.parametrize("dev_key", [DEFAULT_DEV_API_KEY, SecretStr(DEFAULT_DEV_API_KEY)])
def test_production_with_dev_api_key_is_refused(dev_key):
    # api_key is a SecretStr, and a SecretStr never compares equal to a str.
    # If verify_production_secrets ever stops unwrapping it, this check
    # silently evaluates False and the service boots to production with the
    # committed dev secret — so this test must keep raising, whether the field
    # was populated from a raw str (env var) or an explicit SecretStr.
    s = Settings(connectors_env="production", api_key=dev_key)
    with pytest.raises(RuntimeError, match="API_KEY"):
        verify_production_secrets(s)


def test_production_with_strong_key_passes():
    s = Settings(connectors_env="production", api_key="a-strong-unique-value")
    verify_production_secrets(s)


def test_missing_google_credentials_never_blocks_startup():
    # A connectors service that cannot reach Drive is degraded, not broken.
    s = Settings(connectors_env="production", api_key="strong", google_credentials_json="")
    verify_production_secrets(s)


def test_missing_github_token_never_blocks_startup():
    # Public repositories work without a token, so its absence is a supported
    # production state rather than a misconfiguration.
    s = Settings(connectors_env="production", api_key="strong", github_token="")
    verify_production_secrets(s)


def test_github_token_never_leaks_via_string_conversion():
    secret = "github_pat_super-secret"
    s = Settings(github_token=secret)

    assert secret not in repr(s)
    assert secret not in str(s)
    assert secret not in str(s.github_token)
    assert s.github_token.get_secret_value() == secret


def test_google_credentials_json_never_leaks_via_string_conversion():
    # Regression: google_credentials_json used to be a plain str, so a failing
    # assertion diff (or any repr/log/traceback) printed the raw service-
    # account key in full. SecretStr must keep that structurally impossible.
    secret = "super-secret-service-account-json-b64"
    s = Settings(google_credentials_json=secret)

    assert secret not in repr(s)
    assert secret not in str(s)
    assert secret not in str(s.google_credentials_json)
    assert s.google_credentials_json.get_secret_value() == secret


def test_api_key_never_leaks_via_string_conversion():
    # Same guarantee as google_credentials_json: the env-bootstrap key carries
    # admin scope, so it must never render in a repr/log/assertion diff.
    secret = "super-secret-bootstrap-api-key"
    s = Settings(api_key=secret)

    assert secret not in repr(s)
    assert secret not in str(s)
    assert secret not in str(s.api_key)
    assert s.api_key.get_secret_value() == secret


def test_consumer_keys_never_leaks_via_string_conversion():
    # consumer_keys holds argon2 hashes rather than plaintext keys, but a hash
    # is still credential material and must not render either.
    secret = '[{"name":"docs","prefix":"abc12345","key_hash":"$argon2id$super-secret"}]'
    s = Settings(consumer_keys=secret)

    assert secret not in repr(s)
    assert secret not in str(s)
    assert secret not in str(s.consumer_keys)
    assert s.consumer_keys.get_secret_value() == secret


def test_partial_writer_config_fails_at_boot_but_disabled_writer_is_supported():
    import pytest
    from src.config import verify_production_secrets

    verify_production_secrets(Settings(connectors_env="production", api_key="real-key"))
    with pytest.raises(RuntimeError, match="GOOGLE_OAUTH_CLIENT_SECRET"):
        verify_production_secrets(
            Settings(
                connectors_env="production",
                api_key="real-key",
                google_oauth_client_id="fake-client",
            )
        )
    settings = Settings(
        google_oauth_client_id="private-client",
        google_oauth_client_secret="private-secret",
        google_oauth_refresh_token="private-refresh",
    )
    assert "private-client" not in repr(settings)
    assert "private-secret" not in repr(settings)
    assert "private-refresh" not in repr(settings)


def test_partial_gmail_config_fails_at_boot_and_secrets_never_leak():
    verify_production_secrets(Settings(connectors_env="production", api_key="real-key"))
    with pytest.raises(RuntimeError, match="GOOGLE_GMAIL_OAUTH_CLIENT_SECRET"):
        verify_production_secrets(
            Settings(
                connectors_env="production",
                api_key="real-key",
                google_gmail_address="misty@utmist.ca",
                google_gmail_oauth_client_id="gmail-client",
            )
        )
    settings = Settings(
        google_gmail_address="misty@utmist.ca",
        google_gmail_oauth_client_id="gmail-private-client",
        google_gmail_oauth_client_secret="gmail-private-secret",
        google_gmail_oauth_refresh_token="gmail-private-refresh",
    )
    verify_production_secrets(
        settings.model_copy(update={"connectors_env": "production", "api_key": SecretStr("real")})
    )
    assert "gmail-private-client" not in repr(settings)
    assert "gmail-private-secret" not in repr(settings)
    assert "gmail-private-refresh" not in repr(settings)


def test_meeting_and_email_doc_writers_can_be_configured_independently():
    # Meeting writer configured without email writer passes boot check.
    verify_production_secrets(
        Settings(
            connectors_env="production",
            api_key="real-key",
            google_oauth_client_id="cid",
            google_oauth_client_secret="csec",
            google_oauth_refresh_token="rtok",
            google_meeting_root_folder_id="meeting-root",
            google_meeting_admin_emails=["infra@utmist.ca"],
        )
    )
    # Email writer configured without meeting writer passes boot check.
    verify_production_secrets(
        Settings(
            connectors_env="production",
            api_key="real-key",
            google_oauth_client_id="cid",
            google_oauth_client_secret="csec",
            google_oauth_refresh_token="rtok",
            google_email_root_folder_id="email-root",
            google_email_admin_emails=["infra@utmist.ca"],
        )
    )
    # Partial email writer configuration fails boot check outside local.
    with pytest.raises(RuntimeError, match="GOOGLE_EMAIL_ADMIN_EMAILS"):
        verify_production_secrets(
            Settings(
                connectors_env="production",
                api_key="real-key",
                google_oauth_client_id="cid",
                google_oauth_client_secret="csec",
                google_oauth_refresh_token="rtok",
                google_email_root_folder_id="email-root",
            )
        )
