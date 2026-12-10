#!/usr/bin/env python
# * coding: utf8 *
"""
test_messaging.py

A module that contains tests for the messaging module.
"""

from mock import patch

from honeycomb import messaging


@patch("os.environ.get", return_value="blah")
@patch("honeycomb.config.get_config_value", return_value=False)
def test_send_email(config_mock, environ_mock):
    assert messaging.send_email("test sub", "test body")


@patch("honeycomb.messaging.SendGridAPIClient")
@patch("honeycomb.messaging.Mail")
@patch("honeycomb.messaging.environ.get", return_value="blah")
@patch(
    "honeycomb.messaging.get_config_value",
    side_effect=[["stdavis@utah.gov", "didupuy@utah.gov"], True],
)
def test_send_email_accepts_multiple_recipients(
    config_mock, environ_mock, mail_mock, client_mock
):
    messaging.send_email("test sub", "test body")

    mail_mock.assert_called_once_with(
        from_email="honeycomb@utah.gov",
        to_emails=["stdavis@utah.gov", "didupuy@utah.gov"],
        subject="test sub",
        plain_text_content="test body",
    )
