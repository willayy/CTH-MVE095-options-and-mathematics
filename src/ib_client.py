import copy
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import ib_async.wrapper
from ib_async import IB, Bag, ComboLeg, Index, MarketOrder, Option, util

if hasattr(ib_async.wrapper, "warningCodes"):
    ib_async.wrapper.warningCodes = ib_async.wrapper.warningCodes | {10349}

DATA_DIRECTORY = Path(__file__).resolve().parent.parent / "data"


class InteractiveBrokersClient:
    def __init__(
        self,
        host: str,
        port: int,
        client_identifier: int,
    ) -> None:
        self.host = host
        self.port = port
        self.client_identifier = client_identifier
        self.interactive_brokers = IB()
        self._expiration_datetimes: dict[tuple[str, str, str, str], datetime] = {}

    def check_connection(self) -> None:
        self.interactive_brokers.connect(
            self.host, self.port, clientId=self.client_identifier
        )
        if not self.interactive_brokers.isConnected():
            raise ConnectionError("Failed to connect to Interactive Brokers.")
        self.interactive_brokers.reqMarketDataType(3)

    def disconnect(self) -> None:
        self.interactive_brokers.disconnect()

    def sleep(self, seconds: float) -> None:
        self.interactive_brokers.sleep(seconds)

    def download_data(
        self,
        symbol: str,
        exchange: str,
        currency: str,
    ) -> Path:
        contract = Index(symbol, exchange, currency)
        self.interactive_brokers.qualifyContracts(contract)
        historical_bars = self.interactive_brokers.reqHistoricalData(
            contract,
            endDateTime="",
            durationStr="10 Y",
            barSizeSetting="1 day",
            whatToShow="TRADES",
            useRTH=True,
            formatDate=1,
        )
        if not historical_bars:
            raise ValueError(f"Historical data unavailable for {symbol}.")
        data_frame = util.df(historical_bars)
        if data_frame is None or data_frame.empty:
            raise ValueError(f"Historical data unavailable for {symbol}.")
        else:
            lowercase_symbol = symbol.lower()
            destination_file = DATA_DIRECTORY / f"{lowercase_symbol}_daily.csv"
            destination_file.parent.mkdir(parents=True, exist_ok=True)
            data_frame.to_csv(destination_file, index=False)
            return destination_file

    def get_current_price(
        self,
        symbol: str,
        exchange: str,
        currency: str,
    ) -> float:
        def read_available_price() -> float | None:
            market_price = market_data.marketPrice()
            candidate_prices = (market_price, market_data.last, market_data.close)
            valid_prices = (
                float(candidate_price)
                for candidate_price in candidate_prices
                if candidate_price is not None
                and math.isfinite(candidate_price)
                and candidate_price > 0.0
            )
            return next(valid_prices, None)

        def poll_current_price() -> float | None:
            self.interactive_brokers.sleep(0.5)
            return read_available_price()

        contract = Index(symbol, exchange, currency)
        self.interactive_brokers.qualifyContracts(contract)
        market_data = self.interactive_brokers.reqMktData(contract, "", False, False)
        attempt_indices = range(20)
        sampled_prices = (poll_current_price() for attempt_index in attempt_indices)
        valid_samples = filter(lambda price: price is not None, sampled_prices)
        resolved_price = next(valid_samples, None)
        self.interactive_brokers.cancelMktData(contract)
        if resolved_price is None:
            raise ValueError(f"Current price unavailable for {symbol}.")
        else:
            return resolved_price

    def fetch_option_chains(
        self,
        symbol: str,
        exchange: str,
        currency: str,
    ) -> tuple[Index, list]:
        underlying_contract = Index(symbol, exchange, currency)
        self.interactive_brokers.qualifyContracts(underlying_contract)
        chains = self.interactive_brokers.reqSecDefOptParams(
            underlying_contract.symbol,
            "",
            underlying_contract.secType,
            underlying_contract.conId,
        )
        return underlying_contract, chains

    def _select_option_chain(
        self,
        underlying_contract: Index,
        chains: list,
        expiration_date_string: str,
    ) -> Any:
        def compute_chain_priority(chain: Any) -> tuple[int, str]:
            expiration_count = len(chain.expirations)
            return -expiration_count, chain.tradingClass

        matching_chains = [
            chain for chain in chains if expiration_date_string in chain.expirations
        ]
        expiration_chains = matching_chains if matching_chains else chains
        exchange_matching_chains = [
            chain
            for chain in expiration_chains
            if chain.exchange == underlying_contract.exchange
        ]
        candidate_chains = (
            exchange_matching_chains if exchange_matching_chains else expiration_chains
        )
        if not candidate_chains:
            raise ValueError(
                f"No option chains available for {underlying_contract.symbol}."
            )
        else:
            return min(candidate_chains, key=compute_chain_priority)

    def get_upcoming_expirations(
        self,
        symbol: str,
        exchange: str,
        currency: str,
    ) -> list[str]:
        _, chains = self.fetch_option_chains(symbol, exchange, currency)
        today_date_string = datetime.now().strftime("%Y%m%d")
        upcoming_expirations = {
            expiration
            for chain in chains
            for expiration in chain.expirations
            if expiration >= today_date_string
        }
        return sorted(upcoming_expirations)

    def get_expiration_datetime(self, contract: Option) -> datetime | None:
        contract_details_list = self.interactive_brokers.reqContractDetails(contract)
        if not contract_details_list or not contract_details_list[0].lastTradeTime:
            return None
        details = contract_details_list[0]
        contract_timezone = ZoneInfo(details.timeZoneId)
        expiration_timestamp = f"{details.realExpirationDate} {details.lastTradeTime}"
        parsed_datetime = datetime.strptime(expiration_timestamp, "%Y%m%d %H:%M:%S")
        return parsed_datetime.replace(tzinfo=contract_timezone)

    def get_seconds_until_expiration(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        expiration_date_string: str,
    ) -> float:
        def fetch_selected_expiration_datetime() -> datetime | None:
            underlying_contract, chains = self.fetch_option_chains(
                symbol, exchange, currency
            )
            selected_chain = self._select_option_chain(
                underlying_contract, chains, expiration_date_string
            )
            option_contract = Option(
                underlying_contract.symbol,
                expiration_date_string,
                exchange=underlying_contract.exchange,
                currency=underlying_contract.currency,
                tradingClass=selected_chain.tradingClass,
            )
            return self.get_expiration_datetime(option_contract)

        def compute_seconds_until_cached_expiration() -> float:
            cache_key = (symbol, exchange, currency, expiration_date_string)
            expiration_datetime = self._expiration_datetimes.get(cache_key)
            if expiration_datetime is None:
                expiration_datetime = fetch_selected_expiration_datetime()
            if expiration_datetime is None:
                return 0.0
            else:
                self._expiration_datetimes[cache_key] = expiration_datetime
                current_time = datetime.now(expiration_datetime.tzinfo)
                remaining_duration = expiration_datetime - current_time
                return remaining_duration.total_seconds()

        parsed_expiration = datetime.strptime(expiration_date_string, "%Y%m%d")
        expiration_date = parsed_expiration.date()
        current_datetime = datetime.now(timezone.utc)
        current_date = current_datetime.date()
        date_difference = expiration_date - current_date
        days_until_expiration = date_difference.days
        if days_until_expiration > 2:
            remaining_days = float(days_until_expiration)
            return remaining_days * 86400.0
        else:
            return compute_seconds_until_cached_expiration()

    def is_contract_expired(self, contract: Option) -> bool:
        expiration_datetime = self.get_expiration_datetime(contract)
        if expiration_datetime is None:
            return True
        current_time = datetime.now(expiration_datetime.tzinfo)
        return current_time >= expiration_datetime

    def select_boundary_strikes(
        self,
        strikes: list[float],
        lower_price: float,
        upper_price: float,
    ) -> tuple[float, float]:
        if not strikes:
            raise ValueError("Available option strikes must not be empty.")
        bounds_are_valid = (
            math.isfinite(lower_price)
            and math.isfinite(upper_price)
            and lower_price <= upper_price
        )
        if not bounds_are_valid:
            raise ValueError(
                f"Price bounds must be finite and ordered, got ({lower_price}, {upper_price})."
            )

        eligible_put_strikes = [
            strike_price for strike_price in strikes if strike_price <= lower_price
        ]
        put_strike = max(eligible_put_strikes) if eligible_put_strikes else min(strikes)

        eligible_call_strikes = [
            strike_price for strike_price in strikes if strike_price >= upper_price
        ]
        call_strike = (
            min(eligible_call_strikes) if eligible_call_strikes else max(strikes)
        )

        return call_strike, put_strike

    def fetch_straddle_margin_impact(
        self,
        call_contract: Option,
        put_contract: Option,
    ) -> float:
        if call_contract.conId <= 0 or put_contract.conId <= 0:
            raise ValueError(
                f"Option contracts must be qualified before margin check for "
                f"{call_contract.symbol}."
            )
        call_leg = ComboLeg(
            conId=call_contract.conId,
            ratio=1,
            action="SELL",
            exchange=call_contract.exchange,
        )
        put_leg = ComboLeg(
            conId=put_contract.conId,
            ratio=1,
            action="SELL",
            exchange=put_contract.exchange,
        )
        straddle_contract = Bag(
            symbol=call_contract.symbol,
            exchange=call_contract.exchange,
            currency=call_contract.currency,
            comboLegs=[call_leg, put_leg],
        )
        order_state = self.interactive_brokers.whatIfOrder(
            straddle_contract, MarketOrder("BUY", 1, tif="DAY")
        )
        raw_margin_change = getattr(order_state, "initMarginChange", "")
        if not raw_margin_change:
            raise ValueError(
                f"Initial margin change unavailable for {call_contract.symbol}."
            )
        margin_change = float(raw_margin_change)
        if (
            not math.isfinite(margin_change)
            or margin_change <= 0.0
            or margin_change >= 1e100
        ):
            raise ValueError(
                f"Initial margin change must be positive and finite, got {margin_change}."
            )
        return margin_change

    def _wait_for_order_fill(self, trade: object, symbol: str) -> None:
        def check_trade_done() -> bool:
            check_done = getattr(trade, "isDone")
            is_done = check_done()
            return bool(is_done)

        def poll_trade_done() -> bool:
            self.interactive_brokers.sleep(0.5)
            return check_trade_done()

        order_is_done = check_trade_done()
        if not order_is_done:
            attempt_indices = range(60)
            poll_results = (poll_trade_done() for attempt_index in attempt_indices)
            completed_polls = filter(bool, poll_results)
            order_is_done = next(completed_polls, False)
        if not order_is_done:
            order = getattr(trade, "order")
            self.interactive_brokers.cancelOrder(order)
            raise RuntimeError(f"Order timed out before filling for {symbol}.")
        trade_status = getattr(trade, "orderStatus", None)
        order_status = getattr(trade_status, "status", "")
        if order_status != "Filled":
            raise RuntimeError(
                f"Order did not fill for {symbol}, status: {order_status}."
            )

    def create_straddle(
        self,
        symbol: str,
        exchange: str,
        currency: str,
        expiration_date_string: str,
        fixed_capital_amount_dollars: float,
        lower_price: float,
        upper_price: float,
    ) -> tuple[Option, Option, int]:
        underlying_contract, chains = self.fetch_option_chains(
            symbol, exchange, currency
        )
        selected_chain = self._select_option_chain(
            underlying_contract, chains, expiration_date_string
        )

        option_query = Option(
            underlying_contract.symbol,
            expiration_date_string,
            exchange=underlying_contract.exchange,
            currency=underlying_contract.currency,
            tradingClass=selected_chain.tradingClass,
        )
        contract_details = self.interactive_brokers.reqContractDetails(option_query)
        call_contracts_by_strike = {
            float(detail.contract.strike): cast(Option, detail.contract)
            for detail in contract_details
            if detail.contract is not None and detail.contract.right == "C"
        }
        put_contracts_by_strike = {
            float(detail.contract.strike): cast(Option, detail.contract)
            for detail in contract_details
            if detail.contract is not None and detail.contract.right == "P"
        }
        common_strikes = (
            call_contracts_by_strike.keys() & put_contracts_by_strike.keys()
        )
        available_strikes = sorted(common_strikes)
        call_strike, put_strike = self.select_boundary_strikes(
            available_strikes, lower_price, upper_price
        )
        call_contract = call_contracts_by_strike[call_strike]
        put_contract = put_contracts_by_strike[put_strike]

        straddle_margin = self.fetch_straddle_margin_impact(
            call_contract, put_contract
        )
        raw_quantity = int(fixed_capital_amount_dollars / straddle_margin)
        order_quantity = max(1, raw_quantity)

        call_order = MarketOrder("SELL", order_quantity, tif="DAY")
        put_order = MarketOrder("SELL", order_quantity, tif="DAY")
        call_trade = self.interactive_brokers.placeOrder(call_contract, call_order)
        put_trade = self.interactive_brokers.placeOrder(put_contract, put_order)
        self._wait_for_order_fill(call_trade, symbol)
        self._wait_for_order_fill(put_trade, symbol)
        return call_contract, put_contract, order_quantity

    def neutralize_straddle(
        self,
        call_contract: Option,
        put_contract: Option,
        order_quantity: int,
    ) -> None:
        if not call_contract.exchange or not put_contract.exchange:
            raise ValueError(
                f"Option contracts must specify an exchange before closing "
                f"{call_contract.symbol}."
            )
        call_order = MarketOrder("BUY", order_quantity, tif="DAY")
        put_order = MarketOrder("BUY", order_quantity, tif="DAY")
        call_trade = self.interactive_brokers.placeOrder(call_contract, call_order)
        put_trade = self.interactive_brokers.placeOrder(put_contract, put_order)
        self._wait_for_order_fill(call_trade, call_contract.symbol)
        self._wait_for_order_fill(put_trade, put_contract.symbol)

    def matches_short_option(
        self,
        portfolio_item: object,
        symbol: str,
        expiration_date_string: str,
    ) -> bool:
        contract = getattr(portfolio_item, "contract", None)
        position = getattr(portfolio_item, "position", 0)
        contract_symbol = getattr(contract, "symbol", "")
        contract_expiration = getattr(contract, "lastTradeDateOrContractMonth", "")
        return (
            contract_symbol == symbol
            and contract_expiration == expiration_date_string
            and position < 0
        )

    def has_open_position(
        self,
        symbol: str,
        expiration_date_string: str,
    ) -> bool:
        return any(
            self.matches_short_option(item, symbol, expiration_date_string)
            for item in self.interactive_brokers.portfolio()
        )

    def find_portfolio_option(
        self,
        symbol: str,
        expiration_date_string: str,
        option_right: str,
    ) -> Option | None:
        return next(
            (
                cast(Option, item.contract)
                for item in self.interactive_brokers.portfolio()
                if self.matches_short_option(item, symbol, expiration_date_string)
                and getattr(item.contract, "right", "") == option_right
            ),
            None,
        )

    def fetch_open_straddle(
        self,
        symbol: str,
        expiration_date_string: str,
    ) -> tuple[Option, Option, int] | None:
        call_contract = self.find_portfolio_option(symbol, expiration_date_string, "C")
        put_contract = self.find_portfolio_option(symbol, expiration_date_string, "P")
        if call_contract is None or put_contract is None:
            return None
        portfolio_items = self.interactive_brokers.portfolio()
        matching_positions = (
            abs(item.position)
            for item in portfolio_items
            if item.contract.conId == call_contract.conId
        )
        raw_quantity = next(matching_positions, 0)
        order_quantity = int(raw_quantity)
        qualified_call = copy.copy(call_contract)
        qualified_put = copy.copy(put_contract)
        qualified_contracts = self.interactive_brokers.qualifyContracts(
            qualified_call, qualified_put
        )
        if len(qualified_contracts) != 2:
            raise ValueError(
                f"Failed to qualify open straddle contracts for "
                f"{symbol} {expiration_date_string}."
            )
        resolved_call = cast(Option, qualified_contracts[0])
        resolved_put = cast(Option, qualified_contracts[1])
        contracts_are_valid = (
            resolved_call is not None
            and resolved_put is not None
            and resolved_call.conId > 0
            and resolved_put.conId > 0
            and bool(resolved_call.exchange)
            and bool(resolved_put.exchange)
        )
        if not contracts_are_valid:
            raise ValueError(
                f"Qualified straddle contracts missing exchange or identifier for "
                f"{symbol} {expiration_date_string}."
            )
        else:
            return resolved_call, resolved_put, order_quantity

    def get_total_unrealized_profit_and_loss(self) -> float:
        def convert_item_to_base_currency(
            portfolio_item: object,
            exchange_rates: dict[str, float],
        ) -> float:
            contract = getattr(portfolio_item, "contract", None)
            contract_currency = getattr(contract, "currency", "")
            exchange_rate = exchange_rates.get(contract_currency, 1.0)
            raw_profit_and_loss = getattr(portfolio_item, "unrealizedPNL")
            item_profit_and_loss = float(raw_profit_and_loss)
            return item_profit_and_loss * exchange_rate

        account_values = self.interactive_brokers.accountValues()
        base_tags = ("UnrealizedPnL", "$LEDGER-UnrealizedPnL")
        base_values = (
            float(account_value.value)
            for account_value in account_values
            if account_value.tag in base_tags and account_value.currency == "BASE"
        )
        base_profit_and_loss = next(base_values, None)
        if base_profit_and_loss is not None:
            return base_profit_and_loss
        else:
            exchange_rate_tags = ("ExchangeRate", "$LEDGER-ExchangeRate")
            exchange_rates = {
                account_value.currency: float(account_value.value)
                for account_value in account_values
                if account_value.tag in exchange_rate_tags
            }
            portfolio_items = self.interactive_brokers.portfolio()
            converted_values = (
                convert_item_to_base_currency(portfolio_item, exchange_rates)
                for portfolio_item in portfolio_items
            )
            return sum(converted_values)

    def get_open_straddles_count(self) -> int:
        return sum(
            1
            for item in self.interactive_brokers.portfolio()
            if item.position < 0 and getattr(item.contract, "right", "") == "C"
        )

    def get_total_account_value(self) -> float:
        return next(
            (
                float(account_value.value)
                for account_value in self.interactive_brokers.accountValues()
                if account_value.tag == "NetLiquidation"
            ),
            0.0,
        )
