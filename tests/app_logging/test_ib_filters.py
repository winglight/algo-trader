"""Tests for IB logging filters."""

from __future__ import annotations

import logging

import pytest

from src.app_logging.ib_filters import IBError300Filter, IBCancelMktDepthFilter, IBWrapperInfoFilter


class TestIBError300Filter:
    """Test the IBError300Filter."""

    def test_filters_error_300_messages(self):
        """Test that error 300 messages are filtered out."""
        filter_instance = IBError300Filter()
        
        # Create a log record that should be filtered
        record = logging.LogRecord(
            name="ib_async.wrapper",
            level=logging.ERROR,
            pathname="",
            lineno=0,
            msg="Error 300: Can't find EId",
            args=(),
            exc_info=None,
        )
        
        assert not filter_instance.filter(record)

    def test_allows_other_messages(self):
        """Test that other messages are not filtered."""
        filter_instance = IBError300Filter()
        
        # Create a log record that should not be filtered
        record = logging.LogRecord(
            name="ib_async.wrapper",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="Normal message",
            args=(),
            exc_info=None,
        )
        
        assert filter_instance.filter(record)

    def test_allows_different_logger(self):
        """Test that messages from different loggers are not filtered."""
        filter_instance = IBError300Filter()
        
        # Create a log record from a different logger
        record = logging.LogRecord(
            name="other.logger",
            level=logging.ERROR,
            pathname="",
            lineno=0,
            msg="Error 300: Can't find EId",
            args=(),
            exc_info=None,
        )
        
        assert filter_instance.filter(record)


class TestIBCancelMktDepthFilter:
    """Test the IBCancelMktDepthFilter."""

    @pytest.mark.parametrize("message", [
        "cancelMktDepth: No reqId found for contract Future(conId=730283094, symbol='MNQ')",
        "cancelMktData: No reqId found for contract Stock(symbol='AAPL')",
        "cancelHistoricalData: No reqId found for contract",
    ])
    def test_filters_cancel_messages(self, message: str):
        """Test that cancel messages are filtered out."""
        filter_instance = IBCancelMktDepthFilter()
        
        # Create a log record that should be filtered
        record = logging.LogRecord(
            name="ib_async.ib",
            level=logging.ERROR,
            pathname="",
            lineno=0,
            msg=message,
            args=(),
            exc_info=None,
        )
        
        assert not filter_instance.filter(record)

    def test_allows_other_messages(self):
        """Test that other messages are not filtered."""
        filter_instance = IBCancelMktDepthFilter()
        
        # Create a log record that should not be filtered
        record = logging.LogRecord(
            name="ib_async.ib",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="Normal IB message",
            args=(),
            exc_info=None,
        )
        
        assert filter_instance.filter(record)


class TestIBWrapperInfoFilter:
    """Test the IBWrapperInfoFilter."""

    @pytest.mark.parametrize(
        "message",
        [
            "position: Position(account='DU...', contract=Future(...))",
            "execDetails Execution(execId='...', time=...)",
            "orderStatus: Trade(contract=Future(symbol='MNQ'), ...)",
            "commissionReport: CommissionReport(execId='...', commission=0.62)",
            "updatePortfolio: PortfolioItem(contract=Future(symbol='ES'), ...)",
        ],
    )
    def test_filters_ib_wrapper_info_noise(self, message: str):
        filt = IBWrapperInfoFilter()
        record = logging.LogRecord(
            name="ib_async.wrapper",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg=message,
            args=(),
            exc_info=None,
        )
        assert not filt.filter(record)

    def test_allows_warning_and_error(self):
        filt = IBWrapperInfoFilter()
        for level in (logging.WARNING, logging.ERROR):
            record = logging.LogRecord(
                name="ib_async.wrapper",
                level=level,
                pathname="",
                lineno=0,
                msg="position: Position(account='DU...')",
                args=(),
                exc_info=None,
            )
            assert filt.filter(record)

    def test_allows_other_loggers(self):
        filt = IBWrapperInfoFilter()
        record = logging.LogRecord(
            name="other.logger",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="position: Position(account='DU...')",
            args=(),
            exc_info=None,
        )
        assert filt.filter(record)

    def test_allows_different_logger(self):
        """Test that messages from different loggers are not filtered."""
        filter_instance = IBCancelMktDepthFilter()
        
        # Create a log record from a different logger
        record = logging.LogRecord(
            name="other.logger",
            level=logging.ERROR,
            pathname="",
            lineno=0,
            msg="cancelMktDepth: No reqId found",
            args=(),
            exc_info=None,
        )
        
        assert filter_instance.filter(record)

    def test_filters_message_in_record_attributes(self):
        """Test that messages in record attributes are also filtered."""
        filter_instance = IBCancelMktDepthFilter()
        
        # Create a log record with the pattern in an attribute
        record = logging.LogRecord(
            name="ib_async.ib",
            level=logging.ERROR,
            pathname="",
            lineno=0,
            msg="Some message",
            args=(),
            exc_info=None,
        )
        record.custom_attr = "cancelMktDepth: No reqId found for contract"
        
        assert not filter_instance.filter(record)

    def test_handles_non_string_attributes(self):
        """Test that non-string attributes don't cause errors."""
        filter_instance = IBCancelMktDepthFilter()
        
        # Create a log record with non-string attributes
        record = logging.LogRecord(
            name="ib_async.ib",
            level=logging.ERROR,
            pathname="",
            lineno=0,
            msg="Normal message",
            args=(),
            exc_info=None,
        )
        record.numeric_attr = 12345
        record.none_attr = None
        
        assert filter_instance.filter(record)
