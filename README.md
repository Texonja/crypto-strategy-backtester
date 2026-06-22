# Crypto Portfolio Backtester

Python crypto portfolio backtesting engine with configurable assets, LONG/SHORT strategy logic, position scaling, cross/isolated margin modeling, liquidation checks, force-close rules, and performance reporting.

## Overview

This project backtests a rule-based crypto portfolio strategy using historical OHLC CSV data.

The backtester loads multiple assets from `config.json`, merges their timelines, applies entry logic based on rolling lows/highs, manages position scaling, models margin usage, checks liquidation risk, and prints final performance statistics.

It is designed as a local research and portfolio-analysis tool. Historical market data and private configuration files are intentionally kept out of the repository.

## Features

- Multi-asset portfolio backtesting
- Config-driven strategy parameters
- LONG and SHORT mode support
- Cross/isolated margin modeling
- Position scaling logic
- Configurable entry lookback period
- Configurable take-profit levels
- Configurable risk/position sizing levels
- Optional compound sizing logic
- Liquidation checks
- Configurable force-close time limit
- Optional Fear & Greed filter support
- Console output and text log generation

## Project Files

- `portfolio_backtester.py` - main backtesting engine
- `config.example.json` - safe example configuration
- `requirements.txt` - Python dependencies
- `.gitignore` - ignored local/private files
- `README.md` - project documentation

## Setup

Install dependencies:

`pip install -r requirements.txt`

Create your private config file by copying the example file:

`config.example.json` → `config.json`

Add your own historical CSV files locally and update the `assets` section in `config.json`.

Run the backtester:

`python portfolio_backtester.py`

## CSV Format

The backtester expects CSV files with at least these columns in order:

`unix,date,symbol,open,high,low,close`

Additional columns are ignored.

## Force Close

Forced time-based closing is controlled from `config.json`:

`"force_close": { "enabled": true, "days": 120 }`

When enabled, any open cycle older than the configured number of days is closed at the current candle close price.

## Security Notes

Never commit:

- `config.json`
- exchange API keys
- private datasets
- large historical CSV files
- generated result files
- account balances or private trading logs

This backtester does not require exchange API keys for normal local use.

## Disclaimer

This project is for educational and portfolio purposes.

It is not financial advice. Backtest results are hypothetical and depend on data quality, assumptions, fees, slippage, and execution modeling.
