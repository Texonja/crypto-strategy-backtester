# Crypto Portfolio Backtester

Current release: [v1.0.0](https://github.com/Texonja/crypto-strategy-backtester/releases/tag/v1.0.0).

Python crypto portfolio backtesting engine with configurable assets, LONG/SHORT strategy logic, position scaling, cross/isolated margin modeling, liquidation checks, force-close rules, and performance reporting.

## Overview

This project backtests a rule-based crypto portfolio strategy using historical OHLC CSV data.

The backtester loads multiple assets from `config.json`, merges their timelines, applies entry logic based on rolling lows/highs, manages position scaling, models margin usage, checks liquidation risk, and prints final performance statistics.

It is designed as a local research and portfolio-analysis tool. The repository includes one BTC sample CSV for a quick start. Keep custom data and private configuration files local.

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
- Simulated taker fees and annualized funding
- Optional fixed monthly withdrawals
- Console output and text log generation

## Project Files

- `backtester.py` - main backtesting engine
- `config.example.json` - safe example configuration
- `requirements.txt` - Python dependencies
- `.gitignore` - ignored local/private files
- `README.md` - project documentation

## Setup

Install dependencies:

`pip install -r requirements.txt`

Copy `config.example.json` to `config.json` in the project directory. The example already points to the bundled BTC sample. For your own data, update the `assets` list with the symbols and CSV paths.

Run `python backtester.py` from the project directory. The backtester prints its summary to the console and writes the trade log to `rezultati_PORTFOLIO.txt`.

## CSV Format

The loader accepts these input formats.

- Legacy: `unix,date,symbol,open,high,low,close`
- Binance Data Vision with headers: `open_time,open,high,low,close` and optional extra columns
- HF Data Library: `datetime,Open,High,Low,Close` and optional extra columns
- Headerless semicolon OHLC: `YYYYMMDD HHMMSS;Open;High;Low;Close;Volume`

Unix timestamps in seconds, milliseconds, microseconds, or nanoseconds are supported. Use one timestamp unit per file.

## Futures costs and margin

The default simulated taker fee is **0.05% per fill**. Configure optional funding under `funding` in `config.json`, with `enabled`, `defaultAnnualPct`, and `annualPctBySymbol`. An asset-level `fundingAnnualPct` overrides the symbol rate. Positive funding is paid by longs and received by shorts. The simulator prorates assumed annual rates against marked position notional.

Cross margin uses portfolio equity, including unrealized PnL, and an optional `position.maintenanceMarginRate`. The default maintenance rate is zero. The engine uses a simplified margin model.

## Force Close

Time-based force-close is effectively disabled by default (`FORCE_CLOSE_DAYS = 18500`, about 50 years). To enable it, set `FORCE_CLOSE_DAYS` near the top of `backtester.py` to the number of days you want. Set it to `None` to disable the timer completely. If you are upgrading an older configuration, move your time limit from the former `force_close` block to this constant.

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

## License
MIT, see [LICENSE](LICENSE).
