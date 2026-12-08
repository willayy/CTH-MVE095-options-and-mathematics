import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import MagicMock, patch

import numpy
import pytest
from ib_async import Option

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.ib_client import InteractiveBrokersClient
from src.main import parse_instrument
from src.trading_bot import (
    Instrument,
    Position,
    TradingBot,
)


def test_parse_instrument() -> None:
    instrument = parse_instrument("spx:cboe:usd")
    assert instrument.symbol == "SPX"
    assert instrument.exchange == "CBOE"
    assert instrument.currency == "USD"


def test_is_within_expiration_window() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    bot.client.get_seconds_until_expiration.return_value = 23.8 * 3600.0
    assert (
        bot.is_within_expiration_window(
            instrument, "20991119", 23.5 * 3600.0, 24.0 * 3600.0
        )
        is True
    )

    bot.client.get_seconds_until_expiration.return_value = 6.0 * 3600.0
    assert (
        bot.is_within_expiration_window(
            instrument, "20991119", 23.5 * 3600.0, 24.0 * 3600.0
        )
        is False
    )


def test_is_contract_expired() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 1)
    client.interactive_brokers = MagicMock()
    mock_details = MagicMock()
    mock_details.realExpirationDate = "20200101"
    mock_details.lastTradeTime = "16:00:00"
    mock_details.timeZoneId = "UTC"
    client.interactive_brokers.reqContractDetails.return_value = [mock_details]

    option = Option("SPX", "20200101", 5000.0, "C", "CBOE")
    assert client.is_contract_expired(option) is True

    mock_details.realExpirationDate = "20990101"
    assert client.is_contract_expired(option) is False

    mock_details.lastTradeTime = ""
    assert client.is_contract_expired(option) is True


def test_select_boundary_strikes() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 1)
    strikes = [4800.0, 4850.0, 4900.0, 4950.0, 5000.0, 5050.0, 5100.0, 5150.0, 5200.0]
    call_strike, put_strike = client.select_boundary_strikes(strikes, 4920.0, 5080.0)
    assert put_strike == 4900.0
    assert call_strike == 5100.0


def test_select_boundary_strikes_on_exact_boundary() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 1)
    strikes = [4800.0, 4900.0, 5000.0, 5100.0, 5200.0]
    call_strike, put_strike = client.select_boundary_strikes(strikes, 4900.0, 5100.0)
    assert put_strike == 4900.0
    assert call_strike == 5100.0


def test_select_boundary_strikes_fallback_when_outside_available_strikes() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 1)
    strikes = [4900.0, 5000.0, 5100.0]
    call_strike, put_strike = client.select_boundary_strikes(strikes, 4700.0, 5300.0)
    assert put_strike == 4900.0
    assert call_strike == 5100.0


def test_find_openable_expirations_and_open_position() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    bot.client.get_upcoming_expirations.return_value = ["20261126", "20991119"]
    bot.client.get_seconds_until_expiration.side_effect = [
        2.0 * 3600.0,
        24.2 * 3600.0,
    ]
    bot.client.has_open_position.return_value = False
    bot.client.get_current_price.return_value = 5000.0
    call_contract = Option("SPX", "20991119", 5100.0, "C", "CBOE", currency="USD")
    put_contract = Option("SPX", "20991119", 4900.0, "P", "CBOE", currency="USD")
    bot.client.create_straddle.return_value = (call_contract, put_contract, 2)

    with patch(
        "src.trading_bot.bayesian_inference", return_value=(4900.0, 5100.0)
    ) as mock_bayesian_inference:
        openable_expirations = bot.find_openable_expirations(instrument)
        assert openable_expirations == ["20991119"]
        bot.open_position(instrument, "20991119")

        bot.client.download_data.assert_called_once_with("SPX", "CBOE", "USD")
        mock_bayesian_inference.assert_called_once_with("SPX", 5000.0, 0.95, 0.995)
        bot.client.create_straddle.assert_called_once_with(
            "SPX", "CBOE", "USD", "20991119", 100000.0, 4900.0, 5100.0
        )
        assert ("SPX", "20991119") in bot.positions
        position = bot.positions[("SPX", "20991119")]
        assert position.lower_price == 4900.0
        assert position.upper_price == 5100.0
        assert position.call_contract == call_contract
        assert position.put_contract == put_contract
        assert position.order_quantity == 2
        assert position.expiration_date == "20991119"


def test_find_openable_expirations_skips_when_position_already_open() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    bot.client.get_upcoming_expirations.return_value = ["20991119"]
    bot.client.has_open_position.return_value = True

    with patch.object(bot, "is_within_expiration_window", return_value=True):
        assert bot.find_openable_expirations(instrument) == []


def test_find_closable_expirations_and_close_position_neutralizes_when_breached() -> (
    None
):
    instrument = Instrument("SPX", "CBOE", "USD")
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    call_contract = Option("SPX", "20991119", 5000.0, "C", "CBOE", currency="USD")
    put_contract = Option("SPX", "20991119", 5000.0, "P", "CBOE", currency="USD")
    bot.positions[("SPX", "20991119")] = Position(
        4900.0, 5100.0, call_contract, put_contract, 2, "20991119"
    )
    bot.client.is_contract_expired.return_value = False
    bot.client.get_current_price.return_value = 5150.0
    bot.client.has_open_position.return_value = True

    assert bot.find_closable_expirations(instrument) == ["20991119"]
    bot.close_position(instrument, "20991119")

    bot.client.neutralize_straddle.assert_called_once_with(
        call_contract, put_contract, 2
    )
    assert ("SPX", "20991119") not in bot.positions


def test_find_closable_expirations_disregards_expired_contract() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    call_contract = Option("SPX", "20200101", 3000.0, "C", "CBOE", currency="USD")
    put_contract = Option("SPX", "20200101", 3000.0, "P", "CBOE", currency="USD")
    bot.positions[("SPX", "20200101")] = Position(
        2900.0, 3100.0, call_contract, put_contract, 2, "20200101"
    )
    bot.client.is_contract_expired.return_value = True

    assert bot.find_closable_expirations(instrument) == []
    assert ("SPX", "20200101") not in bot.positions
    assert bot.client.neutralize_straddle.call_count == 0


def test_recover_positions_recovers_boundary_on_restart() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    bot.client.get_upcoming_expirations.return_value = ["20991119"]
    bot.client.has_open_position.return_value = True
    call_contract = Option("SPX", "20991119", 5000.0, "C", "CBOE", currency="USD")
    put_contract = Option("SPX", "20991119", 5000.0, "P", "CBOE", currency="USD")
    bot.client.fetch_open_straddle.return_value = (call_contract, put_contract, 2)
    bot.client.is_contract_expired.return_value = False
    bot.client.get_current_price.return_value = 5000.0

    with patch("src.trading_bot.bayesian_inference", return_value=(4920.0, 5080.0)):
        bot.recover_positions(instrument)
        assert bot.find_closable_expirations(instrument) == []

    bot.client.download_data.assert_called_once_with("SPX", "CBOE", "USD")
    assert ("SPX", "20991119") in bot.positions
    assert bot.positions[("SPX", "20991119")].lower_price == 4920.0
    assert bot.positions[("SPX", "20991119")].upper_price == 5080.0


def test_log_status_prints_profit_and_loss_and_count(capsys) -> None:
    instruments = [Instrument("SPX", "CBOE", "USD")]
    bot = TradingBot(
        instruments,
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    bot.client.get_total_unrealized_profit_and_loss.return_value = 150.25
    bot.client.get_total_account_value.return_value = 997702.64
    bot.client.get_open_straddles_count.return_value = 1

    with patch("src.trading_bot.datetime") as mock_datetime:
        mock_datetime.now.return_value = datetime(2026, 12, 2, 17, 38, 0)
        bot.log_status()
    captured = capsys.readouterr()
    assert (
        captured.out.strip()
        == "[2026-12-02 17:38:00] Current Positions P/L: +150.25 | Total Account Value: 997702.64 | Open Positions: 1"
    )


class SimulatedMarketClient:
    def __init__(
        self,
        expiration_schedule: list[tuple[str, int]],
        hourly_prices: dict[str, list[float]],
    ) -> None:
        self.expiration_schedule = expiration_schedule
        self.hourly_prices = hourly_prices
        self.current_hour = 0
        self.open_positions: set[tuple[str, str]] = set()
        self.opened_positions_log: list[tuple[str, str, int]] = []
        self.neutralized_positions_log: list[tuple[str, str, int]] = []

    def download_data(
        self,
        symbol: str,
        exchange: str,
        currency: str,
    ) -> None:
        return None

    def get_current_price(
        self,
        symbol: str,
        exchange: str,
        currency: str,
    ) -> float:
        return self.hourly_prices[symbol][self.current_hour]

    def get_upcoming_expirations(
        self,
        symbol: str,
        exchange: str,
        currency: str,
    ) -> list[str]:
        return [
            expiration_date
            for expiration_date, expiration_hour in self.expiration_schedule
            if expiration_hour > self.current_hour
        ]

    def get_seconds_until_expiration(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        expiration_date: str,
    ) -> float:
        for scheduled_expiration_date, expiration_hour in self.expiration_schedule:
            if scheduled_expiration_date == expiration_date:
                remaining_hours = expiration_hour - self.current_hour
                return float(remaining_hours * 3600)
        return 0.0

    def has_open_position(
        self,
        symbol: str,
        expiration_date: str,
    ) -> bool:
        if (symbol, expiration_date) not in self.open_positions:
            return False
        for scheduled_expiration_date, expiration_hour in self.expiration_schedule:
            if (
                scheduled_expiration_date == expiration_date
                and self.current_hour >= expiration_hour
            ):
                self.open_positions.discard((symbol, expiration_date))
                return False
        return True

    def create_straddle(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        expiration_date: str,
        fixed_capital_amount_dollars: float,
        lower_price: float,
        upper_price: float,
    ) -> tuple[Option, Option, int]:
        self.open_positions.add((symbol, expiration_date))
        self.opened_positions_log.append((symbol, expiration_date, self.current_hour))
        call_contract = Option(
            symbol, expiration_date, upper_price, "C", exchange, currency=currency
        )
        put_contract = Option(
            symbol, expiration_date, lower_price, "P", exchange, currency=currency
        )
        return call_contract, put_contract, 1

    def is_contract_expired(
        self,
        contract: Option,
    ) -> bool:
        for scheduled_expiration_date, expiration_hour in self.expiration_schedule:
            if scheduled_expiration_date == contract.lastTradeDateOrContractMonth:
                is_expired = self.current_hour >= expiration_hour
                if is_expired:
                    position_key = (
                        contract.symbol,
                        contract.lastTradeDateOrContractMonth,
                    )
                    self.open_positions.discard(position_key)
                return is_expired
        return True

    def neutralize_straddle(
        self,
        call_contract: Option,
        put_contract: Option,
        order_quantity: int,
    ) -> None:
        position_key = (
            call_contract.symbol,
            call_contract.lastTradeDateOrContractMonth,
        )
        self.open_positions.discard(position_key)
        self.neutralized_positions_log.append(
            (
                call_contract.symbol,
                call_contract.lastTradeDateOrContractMonth,
                self.current_hour,
            )
        )

    def fetch_open_straddle(
        self,
        symbol: str,
        expiration_date: str,
    ) -> tuple[Option, Option, int] | None:
        return None

    def get_total_unrealized_profit_and_loss(self) -> float:
        return 0.0

    def get_total_account_value(self) -> float:
        return 1000000.0

    def get_open_straddles_count(self) -> int:
        return len(self.open_positions)

    def sleep(self, seconds: float) -> None:
        return None


def test_property_week_uptime_deterministic_invariants() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    expiration_schedule = [
        ("20261201", 40),
        ("20261202", 64),
        ("20261203", 88),
        ("20261204", 112),
        ("20261207", 184),
    ]
    hourly_prices_list = [5000.0] * 168
    hourly_prices_list[50] = 5200.0
    hourly_prices_list[70] = 4800.0

    simulated_market_client = SimulatedMarketClient(
        expiration_schedule, {"SPX": hourly_prices_list}
    )
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        30.0,
    )
    bot.client = cast(InteractiveBrokersClient, simulated_market_client)

    with patch(
        "src.trading_bot.bayesian_inference",
        side_effect=lambda symbol, price, coverage, decay: (
            price - 100.0,
            price + 100.0,
        ),
    ):
        for current_hour in range(168):
            simulated_market_client.current_hour = current_hour
            bot.run_iteration()

            assert len(bot.positions) <= 1
            assert len(bot.positions) == len(simulated_market_client.open_positions)

            for (
                symbol,
                expiration_date,
            ), active_position in bot.positions.items():
                for scheduled_date, scheduled_hour in expiration_schedule:
                    if scheduled_date == expiration_date:
                        assert current_hour < scheduled_hour

                current_price = simulated_market_client.get_current_price(
                    "SPX", "CBOE", "USD"
                )
                assert (
                    active_position.lower_price
                    <= current_price
                    <= active_position.upper_price
                )

    expected_opened_positions_log = [
        ("SPX", "20261201", 16),
        ("SPX", "20261202", 40),
        ("SPX", "20261203", 64),
        ("SPX", "20261204", 88),
        ("SPX", "20261207", 160),
    ]
    assert simulated_market_client.opened_positions_log == expected_opened_positions_log
    assert len(simulated_market_client.opened_positions_log) == 5

    opened_expiration_dates = [
        expiration_date
        for symbol, expiration_date, hour in simulated_market_client.opened_positions_log
    ]
    assert len(opened_expiration_dates) == len(set(opened_expiration_dates))

    expected_neutralized_positions_log = [
        ("SPX", "20261202", 50),
        ("SPX", "20261203", 70),
    ]
    assert (
        simulated_market_client.neutralized_positions_log
        == expected_neutralized_positions_log
    )

    neutralized_expirations = {
        expiration_date
        for symbol, expiration_date, hour in simulated_market_client.neutralized_positions_log
    }
    assert "20261201" not in neutralized_expirations
    assert "20261204" not in neutralized_expirations

    assert ("SPX", "20261207") in bot.positions
    assert len(bot.positions) == 1


def test_property_week_uptime_randomized_invariants() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    expiration_schedule = [
        ("20261201", 40),
        ("20261202", 64),
        ("20261203", 88),
        ("20261204", 112),
        ("20261207", 184),
    ]

    for seed_index in range(15):
        random_generator = numpy.random.default_rng(seed_index + 100)
        random_price_increments = random_generator.normal(0.0, 15.0, 168)
        simulated_prices = 5000.0 + numpy.cumsum(random_price_increments)
        hourly_prices_dictionary = {"SPX": [float(price) for price in simulated_prices]}

        simulated_market_client = SimulatedMarketClient(
            expiration_schedule, hourly_prices_dictionary
        )
        bot = TradingBot(
            [instrument],
            "127.0.0.1",
            7497,
            10,
            100000.0,
            0.95,
            0.995,
            30.0,
        )
        bot.client = cast(InteractiveBrokersClient, simulated_market_client)

        expected_opened_positions: list[tuple[str, str, int]] = []
        expected_neutralized_positions: list[tuple[str, str, int]] = []

        for expiration_date, expiration_hour in expiration_schedule:
            opening_hour = expiration_hour - 24
            if opening_hour < 168:
                expected_opened_positions.append(("SPX", expiration_date, opening_hour))
                initial_price = hourly_prices_dictionary["SPX"][opening_hour]
                lower_price = initial_price - 100.0
                upper_price = initial_price + 100.0

                for check_hour in range(opening_hour + 1, min(expiration_hour, 168)):
                    check_price = hourly_prices_dictionary["SPX"][check_hour]
                    if check_price < lower_price or check_price > upper_price:
                        expected_neutralized_positions.append(
                            ("SPX", expiration_date, check_hour)
                        )
                        break

        with patch(
            "src.trading_bot.bayesian_inference",
            side_effect=lambda symbol, price, coverage, decay: (
                price - 100.0,
                price + 100.0,
            ),
        ):
            for current_hour in range(168):
                simulated_market_client.current_hour = current_hour
                bot.run_iteration()

                assert len(bot.positions) <= 1
                assert len(bot.positions) == len(simulated_market_client.open_positions)

                for (
                    symbol,
                    expiration_date,
                ), active_position in bot.positions.items():
                    current_price = simulated_market_client.get_current_price(
                        "SPX", "CBOE", "USD"
                    )
                    assert (
                        active_position.lower_price
                        <= current_price
                        <= active_position.upper_price
                    )

        assert simulated_market_client.opened_positions_log == expected_opened_positions
        assert (
            simulated_market_client.neutralized_positions_log
            == expected_neutralized_positions
        )

        opened_dates = [
            expiration_date
            for symbol, expiration_date, hour in simulated_market_client.opened_positions_log
        ]
        assert len(opened_dates) == len(set(opened_dates))


# //AI-GENERATED TEST
def test_fetch_straddle_margin_impact_queries_combined_bag() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    order_state = MagicMock()
    order_state.initMarginChange = "5712.38"
    client.interactive_brokers.whatIfOrder.return_value = order_state

    call_contract = Option(
        "ESTX50",
        "20261204",
        6325.0,
        "C",
        "EUREX",
        currency="EUR",
        conId=101,
    )
    put_contract = Option(
        "ESTX50",
        "20261204",
        6100.0,
        "P",
        "EUREX",
        currency="EUR",
        conId=202,
    )

    margin_impact = client.fetch_straddle_margin_impact(call_contract, put_contract)

    assert margin_impact == 5712.38
    client.interactive_brokers.whatIfOrder.assert_called_once()
    submitted_contract, submitted_order = (
        client.interactive_brokers.whatIfOrder.call_args.args
    )
    assert submitted_contract.symbol == "ESTX50"
    assert submitted_contract.exchange == "EUREX"
    assert submitted_contract.currency == "EUR"
    assert len(submitted_contract.comboLegs) == 2
    assert submitted_contract.comboLegs[0].conId == 101
    assert submitted_contract.comboLegs[0].action == "SELL"
    assert submitted_contract.comboLegs[1].conId == 202
    assert submitted_contract.comboLegs[1].action == "SELL"
    assert submitted_order.action == "BUY"
    assert submitted_order.totalQuantity == 1


# AI-GENERATED TEST
def test_get_current_price_polls_until_delayed_price_arrives() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    market_data = MagicMock()
    market_data.marketPrice.side_effect = [float("nan"), float("nan"), 7225.41]
    market_data.last = float("nan")
    market_data.close = float("nan")
    client.interactive_brokers.reqMktData.return_value = market_data

    resolved_price = client.get_current_price("SPX", "CBOE", "USD")

    assert resolved_price == 7225.41
    assert client.interactive_brokers.sleep.call_count == 3
    client.interactive_brokers.cancelMktData.assert_called_once()


# AI-GENERATED TEST
def test_get_current_price_raises_when_price_remains_unavailable() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    market_data = MagicMock()
    market_data.marketPrice.return_value = float("nan")
    market_data.last = float("nan")
    market_data.close = float("nan")
    client.interactive_brokers.reqMktData.return_value = market_data

    with pytest.raises(ValueError):
        client.get_current_price("ESTX50", "EUREX", "EUR")

    assert client.interactive_brokers.sleep.call_count == 20
    client.interactive_brokers.cancelMktData.assert_called_once()


# AI-GENERATED TEST
def test_select_boundary_strikes_rejects_non_finite_or_empty_inputs() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    strikes = [5325.0, 6100.0, 6300.0, 6655.0]

    with pytest.raises(ValueError):
        client.select_boundary_strikes(strikes, float("nan"), float("nan"))

    with pytest.raises(ValueError):
        client.select_boundary_strikes(strikes, 6300.0, 6100.0)

    with pytest.raises(ValueError):
        client.select_boundary_strikes([], 6100.0, 6300.0)


# AI-GENERATED TEST
def test_fetch_straddle_margin_impact_rejects_unqualified_contracts() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    call_contract = Option(
        "ESTX50",
        "20261208",
        7000.0,
        "C",
        "EUREX",
        currency="EUR",
        conId=0,
    )
    put_contract = Option(
        "ESTX50",
        "20261208",
        5325.0,
        "P",
        "EUREX",
        currency="EUR",
        conId=202,
    )

    with pytest.raises(ValueError):
        client.fetch_straddle_margin_impact(call_contract, put_contract)

    client.interactive_brokers.whatIfOrder.assert_not_called()


# AI-GENERATED TEST
def test_create_straddle_uses_expiration_contract_details_instead_of_chain_union() -> (
    None
):
    def build_detail(strike: float, right: str, contract_identifier: int) -> MagicMock:
        detail = MagicMock()
        detail.contract = Option(
            "ESTX50",
            "20261208",
            strike,
            right,
            "EUREX",
            currency="EUR",
            tradingClass="OEXP",
            conId=contract_identifier,
        )
        return detail

    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    option_chain = MagicMock()
    option_chain.exchange = "EUREX"
    option_chain.tradingClass = "OEXP"
    option_chain.expirations = {"20261208", "20261218"}
    option_chain.strikes = [5325.0, 6100.0, 6300.0, 6655.0, 7000.0]
    client.interactive_brokers.reqSecDefOptParams.return_value = [option_chain]
    client.interactive_brokers.reqContractDetails.return_value = [
        build_detail(6100.0, "C", 101),
        build_detail(6100.0, "P", 102),
        build_detail(6655.0, "C", 201),
        build_detail(6655.0, "P", 202),
    ]
    order_state = MagicMock()
    order_state.initMarginChange = "100000.0"
    client.interactive_brokers.whatIfOrder.return_value = order_state
    filled_trade = MagicMock()
    filled_trade.isDone.return_value = True
    filled_trade.orderStatus.status = "Filled"
    client.interactive_brokers.placeOrder.return_value = filled_trade

    call_contract, put_contract, order_quantity = client.create_straddle(
        "ESTX50",
        "EUREX",
        "EUR",
        "20261208",
        400000.0,
        6150.0,
        6800.0,
    )

    assert call_contract.strike == 6655.0
    assert call_contract.conId == 201
    assert put_contract.strike == 6100.0
    assert put_contract.conId == 102
    assert order_quantity == 4
    assert client.interactive_brokers.placeOrder.call_count == 2


# AI-GENERATED TEST
def test_fetch_open_straddle_qualifies_portfolio_contracts_missing_exchange() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    portfolio_call = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "",
        currency="EUR",
        conId=301,
    )
    portfolio_put = Option(
        "ESTX50",
        "20261209",
        6105.0,
        "P",
        "",
        currency="EUR",
        conId=302,
    )
    call_item = MagicMock(contract=portfolio_call, position=-5.0)
    put_item = MagicMock(contract=portfolio_put, position=-5.0)
    client.interactive_brokers.portfolio.return_value = [call_item, put_item]

    qualified_call = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "EUREX",
        currency="EUR",
        conId=301,
    )
    qualified_put = Option(
        "ESTX50",
        "20261209",
        6105.0,
        "P",
        "EUREX",
        currency="EUR",
        conId=302,
    )
    client.interactive_brokers.qualifyContracts.return_value = [
        qualified_call,
        qualified_put,
    ]

    result = client.fetch_open_straddle("ESTX50", "20261209")

    assert result is not None
    call_contract, put_contract, order_quantity = result
    assert call_contract.exchange == "EUREX"
    assert put_contract.exchange == "EUREX"
    assert order_quantity == 5
    assert portfolio_call.exchange == ""
    assert portfolio_put.exchange == ""
    client.interactive_brokers.qualifyContracts.assert_called_once()


# AI-GENERATED TEST
def test_fetch_open_straddle_raises_when_contract_qualification_fails() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    portfolio_call = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "",
        currency="EUR",
        conId=301,
    )
    portfolio_put = Option(
        "ESTX50",
        "20261209",
        6105.0,
        "P",
        "",
        currency="EUR",
        conId=302,
    )
    call_item = MagicMock(contract=portfolio_call, position=-5.0)
    put_item = MagicMock(contract=portfolio_put, position=-5.0)
    client.interactive_brokers.portfolio.return_value = [call_item, put_item]
    client.interactive_brokers.qualifyContracts.return_value = [portfolio_call]

    with pytest.raises(ValueError):
        client.fetch_open_straddle("ESTX50", "20261209")


# AI-GENERATED TEST
def test_neutralize_straddle_rejects_contracts_without_exchange() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    call_contract = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "",
        currency="EUR",
        conId=301,
    )
    put_contract = Option(
        "ESTX50",
        "20261209",
        6105.0,
        "P",
        "EUREX",
        currency="EUR",
        conId=302,
    )

    with pytest.raises(ValueError):
        client.neutralize_straddle(call_contract, put_contract, 5)

    client.interactive_brokers.placeOrder.assert_not_called()


# AI-GENERATED TEST
def test_recover_positions_uses_distinct_strikes_without_recomputing_bounds() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    trading_bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    trading_bot.client = MagicMock()
    trading_bot.client.get_upcoming_expirations.return_value = ["20991119"]
    trading_bot.client.has_open_position.return_value = True
    call_contract = Option("SPX", "20991119", 5100.0, "C", "CBOE", currency="USD")
    put_contract = Option("SPX", "20991119", 4900.0, "P", "CBOE", currency="USD")
    trading_bot.client.fetch_open_straddle.return_value = (
        call_contract,
        put_contract,
        2,
    )
    trading_bot.client.is_contract_expired.return_value = False
    trading_bot.client.get_current_price.return_value = 5150.0

    bayesian_patch = patch("src.trading_bot.bayesian_inference")
    with bayesian_patch as mock_bayesian_inference:
        trading_bot.recover_positions(instrument)

    trading_bot.client.download_data.assert_not_called()
    trading_bot.client.get_current_price.assert_not_called()
    mock_bayesian_inference.assert_not_called()
    position_key = ("SPX", "20991119")
    assert position_key in trading_bot.positions
    recovered_position = trading_bot.positions[position_key]
    assert recovered_position.lower_price == 4900.0
    assert recovered_position.upper_price == 5100.0
    assert recovered_position.call_contract == call_contract
    assert recovered_position.put_contract == put_contract
    assert recovered_position.order_quantity == 2
    assert recovered_position.expiration_date == "20991119"

    closable_expirations = trading_bot.find_closable_expirations(instrument)
    assert closable_expirations == ["20991119"]


# AI-GENERATED TEST
def test_download_data_raises_when_historical_bars_are_empty() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    client.interactive_brokers.reqHistoricalData.return_value = []
    temporary_directory = TemporaryDirectory()
    output_directory = Path(temporary_directory.name)
    destination_file = output_directory / "estx50_daily.csv"
    data_directory_patch = patch("src.ib_client.DATA_DIRECTORY", output_directory)
    expected_error = pytest.raises(
        ValueError, match=r"Historical data unavailable for ESTX50\."
    )

    with data_directory_patch, expected_error:
        client.download_data("ESTX50", "EUREX", "EUR")

    file_exists = destination_file.exists()
    directory_entries = output_directory.iterdir()
    created_files = list(directory_entries)
    temporary_directory.cleanup()
    assert file_exists is False
    assert created_files == []
    client.interactive_brokers.reqHistoricalData.assert_called_once()


# AI-GENERATED TEST
def test_get_total_unrealized_profit_and_loss_uses_base_ledger_value() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    euro_unrealized = MagicMock(tag="UnrealizedPnL", currency="EUR", value="100.0")
    dollar_unrealized = MagicMock(tag="UnrealizedPnL", currency="USD", value="-50.0")
    base_unrealized = MagicMock(
        tag="$LEDGER-UnrealizedPnL",
        currency="BASE",
        value="62.5",
    )
    client.interactive_brokers.accountValues.return_value = [
        euro_unrealized,
        dollar_unrealized,
        base_unrealized,
    ]
    portfolio_item = MagicMock(unrealizedPNL=999.0)
    client.interactive_brokers.portfolio.return_value = [portfolio_item]

    total_profit_and_loss = client.get_total_unrealized_profit_and_loss()

    assert total_profit_and_loss == 62.5
    client.interactive_brokers.portfolio.assert_not_called()


# AI-GENERATED TEST
def test_get_total_unrealized_profit_and_loss_converts_mixed_currencies() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    euro_unrealized = MagicMock(tag="UnrealizedPnL", currency="EUR", value="200.0")
    euro_rate = MagicMock(tag="$LEDGER-ExchangeRate", currency="EUR", value="0.875")
    dollar_rate = MagicMock(tag="$LEDGER-ExchangeRate", currency="USD", value="0.75")
    client.interactive_brokers.accountValues.return_value = [
        euro_unrealized,
        euro_rate,
        dollar_rate,
    ]
    euro_contract = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "EUREX",
        currency="EUR",
        conId=401,
    )
    dollar_contract = Option(
        "SPX",
        "20261209",
        6000.0,
        "C",
        "CBOE",
        currency="USD",
        conId=402,
    )
    euro_item = MagicMock(contract=euro_contract, unrealizedPNL=200.0)
    dollar_item = MagicMock(contract=dollar_contract, unrealizedPNL=-80.0)
    client.interactive_brokers.portfolio.return_value = [euro_item, dollar_item]

    total_profit_and_loss = client.get_total_unrealized_profit_and_loss()

    assert total_profit_and_loss == 115.0


# AI-GENERATED TEST
def test_neutralize_straddle_waits_until_orders_fill() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    call_contract = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "EUREX",
        currency="EUR",
        conId=301,
    )
    put_contract = Option(
        "ESTX50",
        "20261209",
        6105.0,
        "P",
        "EUREX",
        currency="EUR",
        conId=302,
    )
    call_trade = MagicMock()
    call_trade.isDone.side_effect = [False, True]
    call_trade.orderStatus.status = "Filled"
    put_trade = MagicMock()
    put_trade.isDone.side_effect = [False, False, True]
    put_trade.orderStatus.status = "Filled"
    client.interactive_brokers.placeOrder.side_effect = [call_trade, put_trade]

    client.neutralize_straddle(call_contract, put_contract, 5)

    assert client.interactive_brokers.placeOrder.call_count == 2
    assert client.interactive_brokers.sleep.call_count == 3
    client.interactive_brokers.cancelOrder.assert_not_called()


# AI-GENERATED TEST
def test_neutralize_straddle_raises_when_order_is_rejected() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    call_contract = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "EUREX",
        currency="EUR",
        conId=301,
    )
    put_contract = Option(
        "ESTX50",
        "20261209",
        6105.0,
        "P",
        "EUREX",
        currency="EUR",
        conId=302,
    )
    cancelled_trade = MagicMock()
    cancelled_trade.isDone.return_value = True
    cancelled_trade.orderStatus.status = "Cancelled"
    filled_trade = MagicMock()
    filled_trade.isDone.return_value = True
    filled_trade.orderStatus.status = "Filled"
    client.interactive_brokers.placeOrder.side_effect = [cancelled_trade, filled_trade]

    with pytest.raises(RuntimeError):
        client.neutralize_straddle(call_contract, put_contract, 5)

    inactive_trade = MagicMock()
    inactive_trade.isDone.return_value = True
    inactive_trade.orderStatus.status = "Inactive"
    client.interactive_brokers.placeOrder.side_effect = [filled_trade, inactive_trade]

    with pytest.raises(RuntimeError):
        client.neutralize_straddle(call_contract, put_contract, 5)

    client.interactive_brokers.cancelOrder.assert_not_called()


# AI-GENERATED TEST
def test_neutralize_straddle_cancels_and_raises_on_order_timeout() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    call_contract = Option(
        "ESTX50",
        "20261209",
        6330.0,
        "C",
        "EUREX",
        currency="EUR",
        conId=301,
    )
    put_contract = Option(
        "ESTX50",
        "20261209",
        6105.0,
        "P",
        "EUREX",
        currency="EUR",
        conId=302,
    )
    pending_call_trade = MagicMock()
    pending_call_trade.isDone.return_value = False
    filled_put_trade = MagicMock()
    filled_put_trade.isDone.return_value = True
    filled_put_trade.orderStatus.status = "Filled"
    client.interactive_brokers.placeOrder.side_effect = [
        pending_call_trade,
        filled_put_trade,
    ]

    with pytest.raises(RuntimeError):
        client.neutralize_straddle(call_contract, put_contract, 5)

    assert client.interactive_brokers.sleep.call_count == 60
    client.interactive_brokers.cancelOrder.assert_called_once_with(
        pending_call_trade.order
    )


# AI-GENERATED TEST
def test_can_open_expiration_rejects_post_close_window_and_allows_pre_close() -> None:
    instrument = Instrument("SPX", "CBOE", "USD")
    bot = TradingBot(
        [instrument],
        "127.0.0.1",
        7497,
        10,
        100000.0,
        0.95,
        0.995,
        3.0,
    )
    bot.client = MagicMock()
    bot.client.has_open_position.return_value = False

    bot.client.get_seconds_until_expiration.return_value = 23.75 * 3600.0
    post_close_allowed = bot.can_open_expiration(instrument, "20991119")
    assert post_close_allowed is False

    bot.client.get_seconds_until_expiration.return_value = 24.2 * 3600.0
    pre_close_allowed = bot.can_open_expiration(instrument, "20991119")
    assert pre_close_allowed is True


# AI-GENERATED TEST
def test_get_seconds_until_expiration_selects_weekly_trading_class() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    current_datetime = datetime.now(timezone.utc)
    current_date = current_datetime.date()
    one_day_offset = timedelta(days=1)
    tomorrow_date = current_date + one_day_offset
    tomorrow_expiration = tomorrow_date.strftime("%Y%m%d")
    monthly_chain = MagicMock()
    monthly_chain.exchange = "CBOE"
    monthly_chain.tradingClass = "SPX"
    monthly_chain.expirations = {tomorrow_expiration, "20270115"}
    weekly_chain = MagicMock()
    weekly_chain.exchange = "CBOE"
    weekly_chain.tradingClass = "SPXW"
    weekly_chain.expirations = {
        tomorrow_expiration,
        "20261215",
        "20261216",
        "20261218",
    }
    client.interactive_brokers.reqSecDefOptParams.return_value = [
        monthly_chain,
        weekly_chain,
    ]
    contract_details = MagicMock()
    contract_details.realExpirationDate = tomorrow_expiration
    contract_details.lastTradeTime = "23:59:59"
    contract_details.timeZoneId = "UTC"
    client.interactive_brokers.reqContractDetails.return_value = [contract_details]

    seconds_until_expiration = client.get_seconds_until_expiration(
        "SPX",
        "CBOE",
        "USD",
        tomorrow_expiration,
    )

    assert seconds_until_expiration > 0.0
    client.interactive_brokers.reqContractDetails.assert_called_once()
    request_arguments = client.interactive_brokers.reqContractDetails.call_args.args
    submitted_contract = request_arguments[0]
    assert submitted_contract.symbol == "SPX"
    assert submitted_contract.exchange == "CBOE"
    assert submitted_contract.currency == "USD"
    assert submitted_contract.lastTradeDateOrContractMonth == tomorrow_expiration
    assert submitted_contract.tradingClass == "SPXW"


# AI-GENERATED TEST
def test_create_straddle_selects_weekly_trading_class() -> None:
    def build_contract_detail(
        strike_price: float,
        option_right: str,
        contract_identifier: int,
    ) -> MagicMock:
        detail = MagicMock()
        detail.contract = Option(
            "SPX",
            "20261217",
            strike_price,
            option_right,
            "CBOE",
            currency="USD",
            tradingClass="SPXW",
            conId=contract_identifier,
        )
        return detail

    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    monthly_chain = MagicMock()
    monthly_chain.exchange = "CBOE"
    monthly_chain.tradingClass = "SPX"
    monthly_chain.expirations = {"20261217", "20270115"}
    weekly_chain = MagicMock()
    weekly_chain.exchange = "CBOE"
    weekly_chain.tradingClass = "SPXW"
    weekly_chain.expirations = {"20261215", "20261216", "20261217", "20261218"}
    client.interactive_brokers.reqSecDefOptParams.return_value = [
        monthly_chain,
        weekly_chain,
    ]
    low_call_detail = build_contract_detail(4900.0, "C", 101)
    low_put_detail = build_contract_detail(4900.0, "P", 102)
    high_call_detail = build_contract_detail(5100.0, "C", 201)
    high_put_detail = build_contract_detail(5100.0, "P", 202)
    client.interactive_brokers.reqContractDetails.return_value = [
        low_call_detail,
        low_put_detail,
        high_call_detail,
        high_put_detail,
    ]
    order_state = MagicMock()
    order_state.initMarginChange = "50000.0"
    client.interactive_brokers.whatIfOrder.return_value = order_state
    filled_trade = MagicMock()
    filled_trade.isDone.return_value = True
    filled_trade.orderStatus.status = "Filled"
    client.interactive_brokers.placeOrder.return_value = filled_trade

    call_contract, put_contract, order_quantity = client.create_straddle(
        "SPX",
        "CBOE",
        "USD",
        "20261217",
        100000.0,
        4920.0,
        5080.0,
    )

    client.interactive_brokers.reqContractDetails.assert_called_once()
    request_arguments = client.interactive_brokers.reqContractDetails.call_args.args
    submitted_contract = request_arguments[0]
    assert submitted_contract.symbol == "SPX"
    assert submitted_contract.exchange == "CBOE"
    assert submitted_contract.currency == "USD"
    assert submitted_contract.lastTradeDateOrContractMonth == "20261217"
    assert submitted_contract.tradingClass == "SPXW"
    assert call_contract.tradingClass == "SPXW"
    assert put_contract.tradingClass == "SPXW"
    assert call_contract.strike == 5100.0
    assert put_contract.strike == 4900.0
    assert order_quantity == 2


# AI-GENERATED TEST
def test_get_seconds_until_expiration_skips_contract_details_for_far_future() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()

    seconds_until_expiration = client.get_seconds_until_expiration(
        "SPX",
        "CBOE",
        "USD",
        "20991231",
    )

    assert seconds_until_expiration > 2 * 86400.0
    client.interactive_brokers.reqSecDefOptParams.assert_not_called()
    client.interactive_brokers.reqContractDetails.assert_not_called()


# AI-GENERATED TEST
def test_get_seconds_until_expiration_caches_near_term_contract_details() -> None:
    client = InteractiveBrokersClient("127.0.0.1", 7497, 10)
    client.interactive_brokers = MagicMock()
    current_datetime = datetime.now(timezone.utc)
    current_date = current_datetime.date()
    one_day_offset = timedelta(days=1)
    tomorrow_date = current_date + one_day_offset
    tomorrow_expiration = tomorrow_date.strftime("%Y%m%d")
    weekly_chain = MagicMock()
    weekly_chain.exchange = "CBOE"
    weekly_chain.tradingClass = "SPXW"
    weekly_chain.expirations = {tomorrow_expiration}
    client.interactive_brokers.reqSecDefOptParams.return_value = [weekly_chain]
    contract_details = MagicMock()
    contract_details.realExpirationDate = tomorrow_expiration
    contract_details.lastTradeTime = "16:00:00"
    contract_details.timeZoneId = "UTC"
    client.interactive_brokers.reqContractDetails.return_value = [contract_details]

    first_remaining_seconds = client.get_seconds_until_expiration(
        "SPX",
        "CBOE",
        "USD",
        tomorrow_expiration,
    )
    second_remaining_seconds = client.get_seconds_until_expiration(
        "SPX",
        "CBOE",
        "USD",
        tomorrow_expiration,
    )

    assert first_remaining_seconds > 0.0
    assert second_remaining_seconds > 0.0
    client.interactive_brokers.reqSecDefOptParams.assert_called_once()
    client.interactive_brokers.reqContractDetails.assert_called_once()
