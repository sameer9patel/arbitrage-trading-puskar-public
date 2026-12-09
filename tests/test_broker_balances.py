import unittest
import io
import urllib.error
from unittest.mock import patch

from backend.broker_balances import normalize_balances
from backend.coindcx_client import CoinDCXClient
from backend.delta_client import DeltaClient


class TestBrokerBalances(unittest.TestCase):
    def test_normalize_separate_wallet_assets_and_locked_funds(self):
        result = normalize_balances({
            "result": [
                {"currency_short_name": "USDT", "balance": "125.50", "locked_balance": "5.50"},
                {"asset_symbol": "INR", "available_balance": "9000", "balance": "9200"}
            ]
        })

        self.assertEqual(result["currency"], "INR")
        self.assertEqual(result["available"], 9000.0)
        self.assertEqual(result["total"], 9200.0)
        self.assertEqual(result["items"][0], {
            "asset": "USDT",
            "available": 125.5,
            "total": 131.0
        })

    def test_normalize_empty_exchange_response(self):
        self.assertEqual(normalize_balances({"result": []}), {
            "available": None,
            "total": None,
            "currency": "",
            "items": []
        })

    def test_coindcx_uses_account_balances_endpoint(self):
        client = CoinDCXClient(api_key="key", api_secret="secret")
        response = {"status": "success", "balances": []}

        with patch.object(client, "_request", return_value=response) as request:
            result = client.get_wallet_balances()

        self.assertTrue(result["authenticated"])
        self.assertEqual(result["data"], response)
        self.assertEqual(request.call_args.args[0], "https://api.coindcx.com/exchange/v1/users/balances")
        self.assertEqual(request.call_args.kwargs["method"], "POST")

    def test_coindcx_preserves_exchange_auth_error(self):
        client = CoinDCXClient(api_key="key", api_secret="secret")
        http_error = urllib.error.HTTPError(
            "https://api.coindcx.com/exchange/v1/users/balances",
            401,
            "Unauthorized",
            None,
            io.BytesIO(b'{"message":"Invalid credentials"}')
        )

        with patch("urllib.request.urlopen", side_effect=http_error):
            result = client.get_wallet_balances()

        self.assertFalse(result["authenticated"])
        self.assertIn("Invalid credentials", result["error"])

    def test_delta_private_balance_does_not_fall_back_to_other_hosts(self):
        client = DeltaClient(api_key="key", api_secret="secret")
        http_error = urllib.error.HTTPError(
            "https://api.india.delta.exchange/v2/wallet/balances",
            401,
            "Unauthorized",
            None,
            io.BytesIO(b'{"error":{"code":"ip_not_whitelisted_for_api_key"}}')
        )

        with patch("urllib.request.urlopen", side_effect=http_error) as request:
            result = client.get_wallet_balances()

        self.assertFalse(result["authenticated"])
        self.assertIn("ip_not_whitelisted_for_api_key", result["error"])
        self.assertEqual(request.call_count, 1)
