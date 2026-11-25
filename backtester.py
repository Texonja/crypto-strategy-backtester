import pandas as pd
import json
import time
import sys
import os
import math
from datetime import datetime, timedelta

# ==============================================================================
# 1. KONFIGURACIJA
# ==============================================================================
CONFIG_FILE = 'config.json'
OUTPUT_FILE = 'rezultati_PORTFOLIO.txt'

# FIKSNO MESECNO POVLACENJE IZ BANKROLLA.
# Promeni samo ovaj broj ako zelis drugi iznos.
MONTHLY_WITHDRAWAL = 0.0
FORCE_CLOSE_DAYS = 18500  # promeni broj dana po zelji; stavi None samo ako ZELIS da potpuno iskljucis time force-close

# Binance Futures taker fee po SVAKOM izvršenom orderu (BUY/DCA/SELL).
# 0.05% = 0.0005. Promeni samo ovaj broj ako želiš drugu fee stopu.
TAKER_FEE_RATE = 0.0005

# ==============================================================================
# FUNDING MODEL (staticki annualized scenario)
# ==============================================================================
# Funding se racuna na TRENUTNI MARK NOTIONAL otvorene pozicije, NE na marginu.
# x2 zato ne menja funding rate, ali ako sa istim kapitalom otvoris 2x veci notional,
# dollar funding je priblizno 2x veci.
#
# Ovaj backtester NEMA istorijski Binance funding po svakom 8h timestampu, pa koristi
# annualized stopu i proracunava je pro-rata kroz vreme. To je stabilan scenario-test.
# Pozitivna stopa: LONG placa / SHORT prima. Negativna stopa radi obrnuto.
#
# Rate-ovi ispod su pretpostavke koje smo vec koristili u analizi. Ako neki simbol
# nije u tabeli, koristi DEFAULT. Sve mozes override-ovati iz config.json bez izmene PY.
FUNDING_ENABLED_DEFAULT = True
FUNDING_DEFAULT_ANNUAL_PCT = 3.00
FUNDING_ANNUAL_PCT_DEFAULTS = {
    'GOOGLUSDT': 3,
    'SPYUSDT':   3,
    'TSLAUSDT':  3,
    'QQQUSDT':   3,
    'NVDAUSDT':  3,
    'KOUSDT':    3,
    'INTCUSDT':  3,
    'BTCUSDT':   3,
    # ETH/SOL/BNB trenutno koriste DEFAULT 3.00%, osim ako ih override-ujes u configu.
}

PORTFOLIO_ASSETS = []

print(f"\n✨ INICIJALIZACIJA BACKTEST-A (NO TIME FORCE-CLOSE)...")

try:
    with open(CONFIG_FILE, 'r') as f:
        RAW_CONFIG = json.load(f)

    PORTFOLIO_ASSETS = RAW_CONFIG.get('assets', [])

    # --- FUNDING CONFIG ---
    # Opcioni config format:
    # "funding": {
    #   "enabled": true,
    #   "defaultAnnualPct": 7.0,
    #   "annualPctBySymbol": {"BTCUSDT": 7.3, "ETHUSDT": 6.5}
    # }
    # Takodje mozes staviti direktno u asset:
    # {"symbol":"ETHUSDT", "file":"ETHCEO.csv", "fundingAnnualPct":6.5}
    FUNDING_CFG = RAW_CONFIG.get('funding', {})
    FUNDING_ENABLED = bool(FUNDING_CFG.get('enabled', FUNDING_ENABLED_DEFAULT))
    FUNDING_DEFAULT_PCT = float(FUNDING_CFG.get('defaultAnnualPct', FUNDING_DEFAULT_ANNUAL_PCT))
    FUNDING_ANNUAL_PCT_BY_SYMBOL = dict(FUNDING_ANNUAL_PCT_DEFAULTS)

    for _sym, _pct in FUNDING_CFG.get('annualPctBySymbol', {}).items():
        FUNDING_ANNUAL_PCT_BY_SYMBOL[str(_sym).upper()] = float(_pct)

    for _asset in PORTFOLIO_ASSETS:
        if 'fundingAnnualPct' in _asset:
            FUNDING_ANNUAL_PCT_BY_SYMBOL[str(_asset['symbol']).upper()] = float(_asset['fundingAnnualPct'])
    # ----------------------

    PRICE_CFG = RAW_CONFIG.get('price', {})
    LOOKBACK_PERIOD = PRICE_CFG.get('lookback', 60)

    lev1 = RAW_CONFIG.get('backtest', {}).get('leverage', 1)
    lev2 = RAW_CONFIG.get('position', {}).get('leverage', 1)
    LEVERAGE = max(lev1, lev2)

    # --- BITNO: ODREDJIVANJE SMERA (LONG ili SHORT) ---
    SIDE = RAW_CONFIG.get('position', {}).get('side', 'LONG').upper()
    # --------------------------------------------------

    MARGIN_TYPE = RAW_CONFIG.get('position', {}).get('type', 'ISOLATED').upper()
    # CROSS koristi portfolio equity (wallet + ukupni unrealized PnL).
    # Default 0.0 namerno prati postojecu uproscenu ISOLATED logiku koja ne modeluje
    # Binance maintenance-margin tierove. Ako zelis strozi/realniji CROSS prag, u
    # position dodaj npr. "maintenanceMarginRate": 0.005.
    CROSS_MAINTENANCE_MARGIN_RATE = max(0.0, float(
        RAW_CONFIG.get('position', {}).get('maintenanceMarginRate', 0.0)
    ))
    INITIAL_PORTFOLIO_BALANCE = RAW_CONFIG.get('backtest', {}).get('initial_balance', 20000.0)

    CAP_CFG = RAW_CONFIG['capital']
    DROP_LEVELS = CAP_CFG['drop']
    PROFIT_CFG = CAP_CFG['profit']
    RISK_CFG = CAP_CFG['risk']
    BASE_MIN = CAP_CFG['min']

    # --- SMART COMPOUND CONFIG ---
    COMPOUND = CAP_CFG.get('compound', False)
    COMPOUND_RATE = CAP_CFG.get('compoundRate', 1.0) # Default 1.0 (100%)
    # -----------------------------

    ORDER_CFG = RAW_CONFIG.get('order', {})
    LIQ_COOLDOWN = ORDER_CFG.get('liquidationCooldown', 60)
    close_cfg = ORDER_CFG.get('close', {})
    ENTRY_COOLDOWN = close_cfg.get('cooldown', ORDER_CFG.get('entryCooldown', 1))
    DCA_COOLDOWNS = ORDER_CFG.get('open', {}).get('cooldown', [])

    FNG_ENABLED = RAW_CONFIG.get('extra', {}).get('fng_enabled', False)
    FNG_FILE = 'fng_history.json'
    FNG_MAX = RAW_CONFIG.get('extra', {}).get('fng_buy_max', 100)

except Exception as e:
    print(f"❌ GREŠKA CONFIG: {e}")
    sys.exit(1)

# ==============================================================================
# 2. SHARED WALLET KLASA
# ==============================================================================
class SharedWallet:
    def __init__(self, initial_balance):
        self.balance = initial_balance
        self.initial_balance = initial_balance
        self.locked_margin = 0.0
        self.total_fees = 0.0
        # Pozitivno = net funding trosak; negativno = net funding primljen.
        self.total_funding = 0.0
        # Samo za CROSS: osvezava se iz portfolio mark cena u main loop-u.
        # ISOLATED ostaje 100% po staroj logici.
        self.cross_unrealized_pnl = 0.0

    def get_free_balance(self):
        free = self.balance - self.locked_margin
        if MARGIN_TYPE == 'CROSS':
            free += self.cross_unrealized_pnl
        return free

    def lock_funds(self, amount, fee=0.0):
        # Za novi order moraju biti dostupni i margin i taker fee.
        # Fee se skida odmah sa wallet balance-a, kao realan trading trošak.
        if self.get_free_balance() >= (amount + fee):
            self.locked_margin += amount
            self.balance -= fee
            self.total_fees += fee
            return True
        return False

    def release_funds(self, amount, pnl, fee=0.0):
        # pnl je GROSS trading PnL od promene cene. Exit taker fee se odbija posebno.
        self.locked_margin -= amount
        self.balance += (pnl - fee)
        self.total_fees += fee
        if self.locked_margin < 0: self.locked_margin = 0

    def apply_funding(self, funding_cost):
        """Primeni funding na wallet.

        funding_cost > 0  => placamo funding, balance pada
        funding_cost < 0  => primamo funding, balance raste
        """
        funding_cost = float(funding_cost)
        self.balance -= funding_cost
        self.total_funding += funding_cost

    def withdraw(self, amount):
        """
        Povlacenje je dozvoljeno samo iz STVARNO SLOBODNOG kapitala.
        Ako nema celog trazenog iznosa, ne povlaci se nista tog meseca.
        Time withdrawal nikad ne moze da napravi negativan Free balance.
        """
        amount = float(amount)
        if amount <= 0:
            return 0.0

        free = self.get_free_balance()
        if free + 1e-9 < amount:
            return 0.0

        self.balance -= amount
        return amount

# ==============================================================================
# 3. LOGIKA BOTA (MODIFIKOVANA ZA SHORT + SMART COMPOUND)
# ==============================================================================
class BotInstance:
    def __init__(self, symbol):
        self.symbol = symbol
        self.positions = []
        self.avg_price = 0.0
        self.total_qty = 0.0
        self.next_drop_price = 0.0
        self.target_profit_price = 0.0
        self.initial_entry_price = 0.0

        self.last_close_time = None
        self.last_liq_time = None
        self.last_open_time = None

        self.stats_total_closes = 0
        self.stats_max_stuck_duration = timedelta(0)
        self.current_cycle_start_time = None
        # BUY/DCA fee-jevi već su skinuti sa walleta kada su orderi izvršeni.
        # Ovo čuvamo samo da bi CLOSE/FORCE log mogao da prikaže NET PnL celog cycle-a.
        self.cycle_entry_fees = 0.0

        # Funding: cycle_funding je net trosak ovog basket-a (pozitivno=placeno).
        # funding_last_time sluzi za pro-rata obracun izmedju globalnih eventova.
        self.cycle_funding = 0.0
        self.funding_last_time = None
        self.stats_total_funding = 0.0

        self.profit_list = PROFIT_CFG
        self.risk_list = RISK_CFG

    def reset(self):
        self.positions = []
        self.avg_price = 0.0
        self.total_qty = 0.0
        self.next_drop_price = 0.0
        self.target_profit_price = 0.0
        self.initial_entry_price = 0.0
        self.last_open_time = None
        self.current_cycle_start_time = None
        self.cycle_entry_fees = 0.0
        self.cycle_funding = 0.0
        self.funding_last_time = None

    def get_current_profit_target(self):
        idx = len(self.positions) - 1
        if idx < 0: return 0.01
        if idx < len(self.profit_list):
            return self.profit_list[idx] / 100.0
        return self.profit_list[-1] / 100.0

    def calculate_entry_amount(self, wallet_obj, is_initial=False):
        effective_min = BASE_MIN

        # --- SMART COMPOUND LOGIKA ---
        if COMPOUND:
            total_pnl = wallet_obj.balance - wallet_obj.initial_balance

            if total_pnl > 0:
                # Ako smo u profitu, koristimo compoundRate
                # virtual_balance = Start + (Profit * Rate)
                virtual_balance = wallet_obj.initial_balance + (total_pnl * COMPOUND_RATE)
            else:
                # Ako smo u minusu, koristimo stvarni balans (smanjujemo rizik)
                virtual_balance = wallet_obj.balance

            ratio = virtual_balance / wallet_obj.initial_balance
            ratio = max(0.1, ratio)
            effective_min = BASE_MIN * ratio
        # -----------------------------

        if is_initial:
            return effective_min
        else:
            dca_idx = len(self.positions) - 1
            if dca_idx < len(self.risk_list):
                multiplier = self.risk_list[dca_idx]
            else:
                multiplier = self.risk_list[-1]
            return effective_min * multiplier

    def update_targets(self, current_price):
        count = len(self.positions)
        if count == 0: return
        p_pct = self.get_current_profit_target()

        # --- RAZLIKA LONG VS SHORT ZA TARGET ---
        if count == 1:
            base_price = self.positions[0][0]
        else:
            base_price = self.avg_price

        if SIDE == 'LONG':
            self.target_profit_price = base_price * (1 + p_pct)
        else: # SHORT
            self.target_profit_price = base_price * (1 - p_pct)
        # ---------------------------------------

        # --- RAZLIKA LONG VS SHORT ZA DCA (DROP) ---
        if count <= len(DROP_LEVELS):
            d_pct = DROP_LEVELS[count - 1] / 100.0
            if SIDE == 'LONG':
                self.next_drop_price = self.initial_entry_price * (1 - d_pct)
            else: # SHORT (Cena raste, mi dokupljujemo iznad)
                self.next_drop_price = self.initial_entry_price * (1 + d_pct)
        else:
            self.next_drop_price = 0.0
        # -------------------------------------------

    def check_global_cooldown(self, current_time_obj):
        if self.last_liq_time is not None:
            diff = (current_time_obj - self.last_liq_time).total_seconds() / 60
            if diff < LIQ_COOLDOWN: return False

        if len(self.positions) == 0 and self.last_close_time is not None:
            diff = (current_time_obj - self.last_close_time).total_seconds() / 60
            if diff < ENTRY_COOLDOWN: return False
        return True

    def check_dca_cooldown(self, current_time_obj):
        dca_idx = len(self.positions) - 1
        if dca_idx < len(DCA_COOLDOWNS):
            required_wait = DCA_COOLDOWNS[dca_idx]
            if self.last_open_time is not None and required_wait > 0:
                diff = (current_time_obj - self.last_open_time).total_seconds() / 60
                if diff < required_wait: return False
        return True

    def get_used_margin(self):
        total_value = sum(p * q for p, q in self.positions)
        return total_value / LEVERAGE

    def get_unrealized_pnl(self, mark_price):
        if not self.positions or mark_price is None:
            return 0.0
        if SIDE == 'LONG':
            return (mark_price - self.avg_price) * self.total_qty
        return (self.avg_price - mark_price) * self.total_qty

    def get_mark_notional(self, mark_price):
        if not self.positions or mark_price is None:
            return 0.0
        return abs(mark_price * self.total_qty)


def get_funding_annual_pct(symbol):
    """Vrati annualized funding % za simbol; ako ga nema, koristi DEFAULT."""
    return float(FUNDING_ANNUAL_PCT_BY_SYMBOL.get(str(symbol).upper(), FUNDING_DEFAULT_PCT))


def accrue_all_funding(wallet, bots, mark_prices, current_time):
    """Naplatiti/odobriti funding svim trenutno otvorenim pozicijama.

    Model je annualized pro-rata: mark_notional * annual_rate * elapsed_time/365d.
    Time ne zavisimo od timezone-a CSV-a niti od tacnog 00/08/16 UTC funding timestampa.
    Za staticki funding scenario ukupni carry je prakticno isti red velicine kao 8h model.
    """
    if not FUNDING_ENABLED:
        return 0.0

    event_net_cost = 0.0
    year_seconds = 365.0 * 24.0 * 60.0 * 60.0

    for sym, b in bots.items():
        if not b.positions:
            continue

        if b.funding_last_time is None:
            b.funding_last_time = current_time
            continue

        elapsed = (current_time - b.funding_last_time).total_seconds()
        if elapsed <= 0:
            continue

        mark = mark_prices.get(sym, b.avg_price)
        if mark is None or mark <= 0:
            b.funding_last_time = current_time
            continue

        annual_pct = get_funding_annual_pct(sym)
        mark_notional = b.get_mark_notional(mark)
        funding_cost = mark_notional * (annual_pct / 100.0) * (elapsed / year_seconds)

        # Pozitivan funding rate: LONG placa, SHORT prima.
        if SIDE == 'SHORT':
            funding_cost = -funding_cost

        wallet.apply_funding(funding_cost)
        b.cycle_funding += funding_cost
        b.stats_total_funding += funding_cost
        b.funding_last_time = current_time
        event_net_cost += funding_cost

    return event_net_cost


def refresh_cross_unrealized(wallet, bots, mark_prices):
    """Osvezi CROSS unrealized PnL po poslednjim poznatim mark cenama.

    Kod ISOLATED namerno vraca 0 i ne menja postojecu margin/liquidation logiku.
    """
    if MARGIN_TYPE != 'CROSS':
        wallet.cross_unrealized_pnl = 0.0
        return 0.0

    total_upnl = 0.0
    for sym, b in bots.items():
        if not b.positions:
            continue
        mark = mark_prices.get(sym, b.avg_price)
        total_upnl += b.get_unrealized_pnl(mark)

    wallet.cross_unrealized_pnl = total_upnl
    return total_upnl


def get_cross_state(wallet, bots, mark_prices, stressed_symbol=None, stressed_price=None):
    """Vrati (equity, unrealized, maintenance, details) za ceo CROSS portfolio.

    stressed_symbol/stressed_price se koristi za trenutni OHLC bar:
    LONG proverava LOW, SHORT proverava HIGH. Ostali asseti koriste poslednji
    poznati close/mark. Time CROSS reaguje na intrabar ekstrem aktuelnog asseta.
    """
    total_upnl = 0.0
    maintenance = 0.0
    details = []

    for sym, b in bots.items():
        if not b.positions:
            continue

        mark = mark_prices.get(sym, b.avg_price)
        if sym == stressed_symbol and stressed_price is not None:
            mark = stressed_price

        upnl = b.get_unrealized_pnl(mark)
        mark_notional = b.get_mark_notional(mark)
        mm = mark_notional * CROSS_MAINTENANCE_MARGIN_RATE

        total_upnl += upnl
        maintenance += mm
        details.append({
            'symbol': sym,
            'mark': mark,
            'avg': b.avg_price,
            'qty': b.total_qty,
            'upnl': upnl,
            'used_margin': b.get_used_margin(),
            'maintenance': mm,
        })

    equity = wallet.balance + total_upnl
    return equity, total_upnl, maintenance, details

# ==============================================================================
# 4. DATA LOADER (LOWEST LOW + HIGHEST HIGH)
# ==============================================================================
def load_and_merge_data():
    dfs = []
    print(f"⏳ Učitavam podatke (SIDE: {SIDE}, LOOKBACK {LOOKBACK_PERIOD} min)...")

    for asset in PORTFOLIO_ASSETS:
        sym = asset['symbol']
        fpath = asset['file']

        if not os.path.exists(fpath):
            print(f"⚠️  Nema fajla {fpath} za {sym}")
            continue

        try:
            # ==============================================================
            # PODRZANA TRI FORMATA
            # ==============================================================
            # A) Stari / legacy Tenk format:
            #    unix,date,symbol,open,high,low,close,...
            #
            # B) Binance Data Vision klines:
            #    open_time,open,high,low,close,volume,close_time,...
            #
            # C) HF Data Library:
            #    datetime,Open,High,Low,Close,Volume,source
            #
            # D) ASCII semicolon OHLC bez headera:
            #    YYYYMMDD HHMMSS;Open;High;Low;Close;Volume
            #
            # BITNO: svi formati se normalizuju na isti interni OHLC +
            # datetime format. Trading logika ispod ovog loadera nije menjana.
            # ==============================================================

            source_format = None

            # Procitaj prva 3 reda samo radi pouzdane detekcije headera.
            with open(fpath, 'r', encoding='utf-8-sig', errors='replace') as fh:
                first_lines = [fh.readline().strip() for _ in range(3)]

            header_line_idx = None
            for idx, line in enumerate(first_lines):
                fields = [x.strip().lower() for x in line.split(',')]
                field_set = set(fields)

                if {'open_time', 'open', 'high', 'low', 'close'}.issubset(field_set):
                    header_line_idx = idx
                    source_format = 'Binance Data Vision klines'
                    break

                if {'unix', 'date', 'symbol', 'open', 'high', 'low', 'close'}.issubset(field_set):
                    header_line_idx = idx
                    source_format = 'legacy named columns'
                    break

                if {'datetime', 'open', 'high', 'low', 'close'}.issubset(field_set):
                    header_line_idx = idx
                    source_format = 'HF Data Library'
                    break

            # ASCII format bez headera: YYYYMMDD HHMMSS;Open;High;Low;Close;Volume
            if source_format is None:
                for line in first_lines:
                    parts = [x.strip() for x in line.split(';')]
                    if len(parts) >= 5:
                        dt_compact = parts[0].replace(' ', '')
                        if len(dt_compact) == 14 and dt_compact.isdigit():
                            source_format = 'ASCII semicolon OHLC'
                            break

            if source_format == 'Binance Data Vision klines':
                # Ako je header npr. drugi red, skiprows preskace sve pre njega.
                df = pd.read_csv(fpath, skiprows=header_line_idx, encoding='utf-8-sig')
                df.columns = [str(c).strip().lower() for c in df.columns]
                df = df[['open_time', 'open', 'high', 'low', 'close']].copy()
                df.rename(columns={'open_time': 'unix'}, inplace=True)
                df['date'] = ''
                df['symbol'] = sym

            elif source_format == 'legacy named columns':
                # VAŽNO: legacy crypto fajlove čitamo tolerantno, ISTO KAO STARI LOADER.
                # Neki stari/spojeni ETH/SOL CSV-ovi imaju promenljiv broj dodatnih
                # kolona kroz fajl (npr. 10 kolona u jednom delu, 14 u drugom).
                # pd.read_csv tada puca sa "Expected N fields ... saw M".
                # Tenk legacy format koristi samo PRVIH 7 polja:
                # unix,date,symbol,open,high,low,close
                data = []
                with open(fpath, 'r', encoding='utf-8-sig', errors='replace') as fh:
                    for line in fh:
                        parts = [p.strip() for p in line.strip().split(',')]
                        if len(parts) < 7:
                            continue

                        first = parts[0].lower()
                        if first in ('unix', 'open_time', 'timestamp', 'datetime'):
                            continue
                        if first.startswith('http'):
                            continue

                        # Namerno ignoriši sve dodatne kolone, kao stari backtester.
                        data.append(parts[:7])

                df = pd.DataFrame(
                    data,
                    columns=['unix', 'date', 'symbol', 'open', 'high', 'low', 'close']
                )
                source_format = 'legacy named columns (tolerant)'

            elif source_format == 'HF Data Library':
                df = pd.read_csv(fpath, skiprows=header_line_idx, encoding='utf-8-sig')
                df.columns = [str(c).strip().lower() for c in df.columns]
                df = df[['datetime', 'open', 'high', 'low', 'close']].copy()

                # HF Data Library daje citljiv datetime umesto unix timestamp-a.
                # Parsiramo ga direktno i pravimo unix samo radi zajednicke
                # normalizacije sa ostala dva formata.
                parsed_dt = pd.to_datetime(df['datetime'], errors='coerce')
                df = df[parsed_dt.notna()].copy()
                parsed_dt = parsed_dt[parsed_dt.notna()]
                df['unix'] = parsed_dt.dt.as_unit('ns').astype('int64') / 1_000_000_000
                df['date'] = parsed_dt.dt.strftime('%Y-%m-%d %H:%M:%S').values
                df['symbol'] = sym
                df.drop(columns=['datetime'], inplace=True)

            elif source_format == 'ASCII semicolon OHLC':
                df = pd.read_csv(
                    fpath,
                    sep=';',
                    header=None,
                    usecols=[0, 1, 2, 3, 4],
                    names=['datetime', 'open', 'high', 'low', 'close'],
                    encoding='utf-8-sig'
                )
                parsed_dt = pd.to_datetime(
                    df['datetime'].astype(str).str.strip(),
                    format='%Y%m%d %H%M%S',
                    errors='coerce'
                )
                df = df[parsed_dt.notna()].copy()
                parsed_dt = parsed_dt[parsed_dt.notna()]
                df['unix'] = parsed_dt.dt.as_unit('ns').astype('int64') / 1_000_000_000
                df['date'] = parsed_dt.dt.strftime('%Y-%m-%d %H:%M:%S').values
                df['symbol'] = sym
                df.drop(columns=['datetime'], inplace=True)

            else:
                # Kompatibilnost sa starim CryptoDataDownload fajlovima gde prvi
                # red ume da bude URL/komentar, a zatim header ili odmah podaci.
                data = []
                with open(fpath, 'r', encoding='utf-8-sig', errors='replace') as fh:
                    for line in fh:
                        parts = [p.strip() for p in line.strip().split(',')]
                        if len(parts) < 7:
                            continue

                        # Preskoci poznate header/komentar redove.
                        first = parts[0].lower()
                        if first in ('unix', 'open_time', 'timestamp', 'datetime'):
                            continue
                        if first.startswith('http'):
                            continue

                        data.append(parts[:7])

                df = pd.DataFrame(
                    data,
                    columns=['unix', 'date', 'symbol', 'open', 'high', 'low', 'close']
                )
                source_format = 'legacy fallback'

            # --------------------------------------------------------------
            # CISCENJE I NORMALIZACIJA TIMESTAMPA
            # --------------------------------------------------------------
            df['unix'] = pd.to_numeric(df['unix'], errors='coerce')
            df.dropna(subset=['unix'], inplace=True)

            if df.empty:
                raise ValueError('nema validnih timestamp redova')

            median_ts = df['unix'].median()
            divisor = 1.0
            if median_ts > 1e17:
                divisor = 1_000_000_000.0  # nanoseconds -> seconds
            elif median_ts > 1e14:
                divisor = 1_000_000.0      # microseconds -> seconds
            elif median_ts > 1e11:
                divisor = 1_000.0          # milliseconds -> seconds
            df['unix'] = df['unix'] / divisor

            # Sirok sanity range da podrzi long-history equity fajlove (npr.
            # TSLA od 2010), a da i dalje odbaci ocigledno pogresne timestampove.
            df = df[(df['unix'] > 315532800) & (df['unix'] < 4102444800)]

            cols_to_float = ['open', 'high', 'low', 'close']
            for col in cols_to_float:
                df[col] = pd.to_numeric(df[col], errors='coerce')
            df.dropna(subset=cols_to_float, inplace=True)

            # Zastita od pogresno pomerenih Binance kolona i nula.
            # Ispravan OHLC mora imati HIGH kao maksimum/opseg i LOW kao minimum/opseg.
            valid_ohlc = (
                (df['open'] > 0) & (df['high'] > 0) & (df['low'] > 0) & (df['close'] > 0) &
                (df['high'] >= df[['open', 'close', 'low']].max(axis=1)) &
                (df['low'] <= df[['open', 'close', 'high']].min(axis=1))
            )
            invalid_count = int((~valid_ohlc).sum())
            if invalid_count:
                print(f"   ⚠️  {sym}: odbacujem {invalid_count} nevalidnih OHLC redova")
                df = df[valid_ohlc].copy()

            if df.empty:
                raise ValueError(
                    'CSV je procitan, ali OHLC nije validan. Proveri format/kolone; '
                    'podrzani su legacy, Binance Data Vision i HF Data Library CSV.'
                )

            ts_seconds = df['unix'].astype('int64')
            df['datetime'] = pd.to_datetime(ts_seconds, unit='s')
            df['symbol'] = sym

            # Spojeni monthly Binance fajlovi mogu biti van redosleda.
            df = df.sort_values('datetime', ascending=True).reset_index(drop=True)

            # Ukloni eventualne duplikate istog minuta u spojenom CSV-u.
            before_dupes = len(df)
            df.drop_duplicates(subset=['datetime'], keep='last', inplace=True)
            duplicate_count = before_dupes - len(df)
            if duplicate_count:
                print(f"   ⚠️  {sym}: uklonjeno {duplicate_count} duplih timestampova")

            # --- LOOKBACK CALCULATIONS ---
            df['lowest_low'] = df['low'].rolling(window=LOOKBACK_PERIOD).min().shift(1)
            df['highest_high'] = df['high'].rolling(window=LOOKBACK_PERIOD).max().shift(1)

            df['date_str'] = df['datetime'].dt.strftime('%Y-%m-%d %H:%M:%S')
            df.dropna(subset=['lowest_low', 'highest_high'], inplace=True)

            df = df[['datetime', 'symbol', 'open', 'high', 'low', 'close',
                     'date_str', 'lowest_low', 'highest_high']]
            dfs.append(df)

            first_dt = df['datetime'].iloc[0] if len(df) else 'N/A'
            last_dt = df['datetime'].iloc[-1] if len(df) else 'N/A'
            print(
                f"   ✅ {sym}: {len(df)} redova "
                f"(Spreman | {source_format} | {first_dt} -> {last_dt})"
            )

        except Exception as e:
            print(f"   ❌ Greška {sym}: {e}")

    if not dfs:
        return []

    print("⏳ Spajam timeline...")
    full_df = pd.concat(dfs)
    full_df = full_df.sort_values('datetime').reset_index(drop=True)

    full_df.rename(columns={
        'datetime': 't', 'symbol': 's', 'open': 'o', 'high': 'h',
        'low': 'l', 'close': 'c', 'date_str': 'd',
        'lowest_low': 'min_x', 'highest_high': 'max_x'
    }, inplace=True)

    all_events = full_df.to_dict('records')
    return all_events

# ==============================================================================
# 5. MAIN RUNNER
# ==============================================================================
def run():
    events = load_and_merge_data()
    if not events: return

    fng_history = {}
    if FNG_ENABLED and os.path.exists(FNG_FILE):
        try:
            with open(FNG_FILE, 'r') as f: fng_history = json.load(f)
        except: pass

    wallet = SharedWallet(INITIAL_PORTFOLIO_BALANCE)
    total_withdrawn = 0.0
    withdrawal_count = 0
    withdrawal_skipped_count = 0

    # Povlacenje se radi na prelazu u novi kalendarski mesec,
    # dakle prvo povlacenje je po zavrsetku prvog meseca backtesta.
    # Ako timeline preskoci ceo mesec, povlacenje se i dalje radi za svaki preskoceni mesec.
    active_month = (events[0]['t'].year, events[0]['t'].month)

    bots = {}
    for asset in PORTFOLIO_ASSETS:
        bots[asset['symbol']] = BotInstance(asset['symbol'])

    # Poslednji poznati close/mark po assetu. CROSS ih koristi za portfolio equity.
    last_mark_prices = {}
    cross_liquidation_count = 0
    cross_liquidation_loss_total = 0.0

    with open(OUTPUT_FILE, 'w') as f:
        f.write(f"LOG: PORTFOLIO RUN | SIDE: {SIDE} | Lev: x{LEVERAGE} | Mode: {MARGIN_TYPE} | LOOKBACK: {LOOKBACK_PERIOD}m | RATE: {COMPOUND_RATE}\n")
        f.write(f"MONTHLY_WITHDRAWAL: {MONTHLY_WITHDRAWAL:.2f} USDT (svaki zavrseni kalendarski mesec)\n")
        f.write(f"TAKER_FEE: {TAKER_FEE_RATE * 100:.4f}% po svakom BUY/DCA/SELL fillu\n")
        f.write(
            f"FUNDING: {'ON' if FUNDING_ENABLED else 'OFF'} | "
            f"model=annualized_pro_rata_mark_notional | default={FUNDING_DEFAULT_PCT:.2f}%/year\n"
        )
        if FUNDING_ENABLED:
            _funding_rates_used = {
                a['symbol']: get_funding_annual_pct(a['symbol']) for a in PORTFOLIO_ASSETS
            }
            f.write(f"FUNDING_RATES_ANNUAL_PCT: {_funding_rates_used}\n")
        if MARGIN_TYPE == 'CROSS':
            f.write(
                f"CROSS_MAINTENANCE_MARGIN_RATE: {CROSS_MAINTENANCE_MARGIN_RATE:.6f} "
                f"(0.0 = isti uprosceni liq princip kao stari ISOLATED model)\n"
            )
        f.write(f"Assets: {[a['symbol'] for a in PORTFOLIO_ASSETS]}\n")
        f.write("=" * 70 + "\n\n")

    print("\n" + "="*80)
    print(f"🚀 PORTFOLIO START | SIDE: {SIDE} | BALANCE: ${wallet.balance:,.2f} | RATE: {COMPOUND_RATE}")
    print(f"💸 MONTHLY WITHDRAWAL: ${MONTHLY_WITHDRAWAL:,.2f} svaki zavrseni kalendarski mesec")
    print(f"💳 TAKER FEE: {TAKER_FEE_RATE * 100:.4f}% po svakom BUY/DCA/SELL fillu")
    print(
        f"💸 FUNDING: {'ON' if FUNDING_ENABLED else 'OFF'} | "
        f"default {FUNDING_DEFAULT_PCT:.2f}%/year | positive rate: LONG pays / SHORT receives"
    )
    if FUNDING_ENABLED:
        print("   Rates: " + ", ".join(
            f"{a['symbol']}={get_funding_annual_pct(a['symbol']):.2f}%" for a in PORTFOLIO_ASSETS
        ))
    print("="*80 + "\n")

    for evt in events:
        sym = evt['s']
        bot = bots.get(sym)
        if not bot: continue

        dt_obj = evt['t']
        dt_str = evt['d']

        # FUNDING do trenutnog eventa naplacujemo PRE povlacenja i PRE liquidation checka.
        # Koristi poslednje poznate mark cene; za aktivni asset to je prethodni close.
        accrue_all_funding(wallet, bots, last_mark_prices, dt_obj)

        # -------------------------
        # 0. FIKSNO MESECNO POVLACENJE
        # -------------------------
        current_month = (dt_obj.year, dt_obj.month)
        while active_month != current_month:
            withdrawn_for_year, withdrawn_for_month = active_month

            free_before = wallet.get_free_balance()
            actually_withdrawn = wallet.withdraw(MONTHLY_WITHDRAWAL)
            free_after = wallet.get_free_balance()

            if actually_withdrawn > 0:
                total_withdrawn += actually_withdrawn
                withdrawal_count += 1

                withdrawal_log = (
                    f"LOG:{dt_str}:PORTFOLIO:MONTHLY_WITHDRAWAL:{actually_withdrawn:.2f}:"
                    f"FOR_MONTH:{withdrawn_for_year}-{withdrawn_for_month:02d}\n"
                )
                with open(OUTPUT_FILE, 'a') as f:
                    f.write(withdrawal_log)
                    f.write(
                        f"Wallet: {wallet.balance:.2f} (Free: {free_after:.2f}) "
                        f"TotalWithdrawn: {total_withdrawn:.2f}\n"
                    )
                    f.write("\n" + "-"*60 + "\n\n")

                print(
                    f"💸 {dt_str} | WITHDRAW za {withdrawn_for_year}-{withdrawn_for_month:02d}: "
                    f"-${actually_withdrawn:,.2f} | Wallet: ${wallet.balance:,.2f} | "
                    f"Free: ${free_after:,.2f} | Total withdrawn: ${total_withdrawn:,.2f}"
                )
            else:
                withdrawal_skipped_count += 1

                skip_log = (
                    f"LOG:{dt_str}:PORTFOLIO:MONTHLY_WITHDRAWAL_SKIPPED:{MONTHLY_WITHDRAWAL:.2f}:"
                    f"FOR_MONTH:{withdrawn_for_year}-{withdrawn_for_month:02d}:"
                    f"FREE_AVAILABLE:{free_before:.2f}\n"
                )
                with open(OUTPUT_FILE, 'a') as f:
                    f.write(skip_log)
                    f.write(
                        f"Wallet: {wallet.balance:.2f} (Free: {free_after:.2f}) "
                        f"TotalWithdrawn: {total_withdrawn:.2f}\n"
                    )
                    f.write("\n" + "-"*60 + "\n\n")

                print(
                    f"⏭️  {dt_str} | WITHDRAW PRESKOCEN za {withdrawn_for_year}-{withdrawn_for_month:02d}: "
                    f"trazeno ${MONTHLY_WITHDRAWAL:,.2f}, Free samo ${free_before:,.2f} | "
                    f"Wallet ostaje ${wallet.balance:,.2f}"
                )

            # Predji na sledeci kalendarski mesec.
            if active_month[1] == 12:
                active_month = (active_month[0] + 1, 1)
            else:
                active_month = (active_month[0], active_month[1] + 1)
        open_p = evt['o']
        high = evt['h']
        low = evt['l']
        close_p = evt['c']
        lowest_in_x = evt['min_x']
        highest_in_x = evt['max_x'] # Za Short

        # Poslednji close je normalni mark za Free/equity izmedju likvidacionih checkova.
        last_mark_prices[sym] = close_p
        refresh_cross_unrealized(wallet, bots, last_mark_prices)

        # -------------------------
        # 1. LIKVIDACIJA CHECK
        # -------------------------
        if MARGIN_TYPE == 'CROSS':
            # CROSS = jedan zajednicki equity za SVE otvorene pozicije.
            # LONG stresira trenutni asset na LOW; SHORT na HIGH.
            if any(b.positions for b in bots.values()):
                stress_price = low if SIDE == 'LONG' else high
                equity, total_upnl, maintenance, liq_details = get_cross_state(
                    wallet,
                    bots,
                    last_mark_prices,
                    stressed_symbol=sym,
                    stressed_price=stress_price,
                )

                if equity <= maintenance:
                    wallet_before = wallet.balance
                    locked_before = wallet.locked_margin
                    open_count = len(liq_details)

                    # Pri CROSS liquidationu ceo shared account se zatvara.
                    # balance + UPNL je ono sto bi ostalo nakon mark-to-market zatvaranja.
                    # Gap/overshoot ne dozvoljavamo da napravi negativan wallet.
                    residual_equity = max(0.0, equity)
                    wallet.balance = residual_equity
                    wallet.locked_margin = 0.0
                    wallet.cross_unrealized_pnl = 0.0

                    account_loss = max(0.0, wallet_before - residual_equity)
                    cross_liquidation_count += 1
                    cross_liquidation_loss_total += account_loss

                    with open(OUTPUT_FILE, 'a') as f:
                        f.write(
                            f"LOG:{dt_str}:PORTFOLIO:CROSS_LIQUIDATED:"
                            f"Equity:{equity:.2f}:Maintenance:{maintenance:.2f}:"
                            f"UPNL:{total_upnl:.2f}:WalletBefore:{wallet_before:.2f}:"
                            f"LockedBefore:{locked_before:.2f}:WalletAfter:{wallet.balance:.2f}:"
                            f"OpenAssets:{open_count}\n"
                        )

                        for d in liq_details:
                            liq_bot = bots[d['symbol']]
                            f.write(
                                f"LOG:{dt_str}:{d['symbol']}:CROSS_LIQUIDATED:"
                                f"UPNL:{d['upnl']:.2f}:AVG:{d['avg']:.2f}:"
                                f"MARK:{d['mark']:.2f}:MARGIN:{d['used_margin']:.2f}:"
                                f"FundingCycle:{liq_bot.cycle_funding:.2f}\n"
                            )

                            liq_bot.last_liq_time = dt_obj
                            if liq_bot.current_cycle_start_time:
                                duration = dt_obj - liq_bot.current_cycle_start_time
                                if duration > liq_bot.stats_max_stuck_duration:
                                    liq_bot.stats_max_stuck_duration = duration
                            liq_bot.reset()

                        f.write("\n" + "-"*60 + "\n")

                    print(
                        f"💀 {dt_str} | PORTFOLIO | CROSS LIQUIDATED 💥 | "
                        f"Equity: ${equity:,.2f} <= MM: ${maintenance:,.2f} | "
                        f"Account loss: -${account_loss:,.2f} | Wallet: ${wallet.balance:,.2f}"
                    )
                    continue

        else:
            # ISOLATED: NAMERNO OSTAVLJENA STARA FORMULA 1:1.
            if len(bot.positions) > 0:
                entry = bot.avg_price
                liq_price = 0.0

                if SIDE == 'LONG':
                    # Long liq je ispod ulaza
                    liq_price = entry * (1 - (1 / LEVERAGE))
                    if LEVERAGE == 1: liq_price = 0.0001
                    is_liquidated = (low <= liq_price)
                else:
                    # Short liq je iznad ulaza
                    liq_price = entry * (1 + (1 / LEVERAGE))
                    is_liquidated = (high >= liq_price)

                if liq_price > 0 and is_liquidated:
                    margin_lost = bot.get_used_margin()
                    wallet.release_funds(margin_lost, -margin_lost)
                    bot.last_liq_time = dt_obj

                    if bot.current_cycle_start_time:
                        duration = dt_obj - bot.current_cycle_start_time
                        if duration > bot.stats_max_stuck_duration:
                            bot.stats_max_stuck_duration = duration

                    log_line = (
                        f"LOG:{dt_str}:{sym}:LIQUIDATED:Lost {margin_lost:.2f}:AVG:{entry:.2f}:"
                        f"FundingCycle:{bot.cycle_funding:.2f}\n"
                    )
                    with open(OUTPUT_FILE, 'a') as f:
                        f.write(log_line)
                        f.write("\n" + "-"*60 + "\n")
                    print(
                        f"💀 {dt_str} | {sym:<8} | LIQUIDATED 💥 | Lost: -${margin_lost:,.2f} | "
                        f"Funding: ${bot.cycle_funding:,.2f} | Wallet: ${wallet.balance:,.2f}"
                    )
                    bot.reset()
                    continue

        # -------------------------
        # 1.5. OPCIONI FORCE CLOSE (broj dana se podesava gore preko FORCE_CLOSE_DAYS)
        # -------------------------
        # None = nema automatskog vremenskog force-close-a.
        # Promeni FORCE_CLOSE_DAYS gore na bilo koji broj dana; None ga potpuno iskljucuje.
        if FORCE_CLOSE_DAYS is not None and len(bot.positions) > 0 and bot.current_cycle_start_time:
            # Izracunaj koliko dugo traje trejd
            duration = dt_obj - bot.current_cycle_start_time

            if duration.days >= FORCE_CLOSE_DAYS:
                # Zatvaramo po trenutnoj ceni (close_p) bez obzira na PnL
                exec_price = close_p
                cost_val = bot.avg_price * bot.total_qty
                revenue = 0.0
                pnl = 0.0

                if SIDE == 'LONG':
                    revenue = exec_price * bot.total_qty
                    gross_pnl = revenue - cost_val
                else: # SHORT
                    gross_pnl = (bot.avg_price - exec_price) * bot.total_qty

                exit_notional = exec_price * bot.total_qty
                exit_fee = exit_notional * TAKER_FEE_RATE
                cycle_total_fees = bot.cycle_entry_fees + exit_fee
                net_cycle_pnl = gross_pnl - cycle_total_fees - bot.cycle_funding

                used_margin = bot.get_used_margin()
                # BUY/DCA fees su već odbijeni ranije; ovde odbijamo samo SELL fee.
                wallet.release_funds(used_margin, gross_pnl, exit_fee)

                bot.last_close_time = dt_obj
                bot.stats_total_closes += 1

                # U CROSS-u ovaj basket je sada realizovan. Privremeno ga skloni iz
                # portfolio UPNL-a pre nego sto logujemo Free balance.
                saved_positions = bot.positions
                saved_qty = bot.total_qty
                bot.positions = []
                bot.total_qty = 0.0
                refresh_cross_unrealized(wallet, bots, last_mark_prices)
                bot.positions = saved_positions
                bot.total_qty = saved_qty

                # Update statistike najduzeg trejda
                if duration > bot.stats_max_stuck_duration:
                    bot.stats_max_stuck_duration = duration

                log_line = f"LOG:{dt_str}:{sym}:FORCE_CLOSE_TIME:{len(bot.positions)}:{bot.total_qty:.4f}:AVG:{bot.avg_price:.2f}:EXIT:{exec_price:.2f}:{net_cycle_pnl:.2f}\n"
                with open(OUTPUT_FILE, 'a') as f:
                    f.write(log_line)
                    f.write(
                        f"Wallet: {wallet.balance:.2f} (Free: {wallet.get_free_balance():.2f}) "
                        f"PnL: {net_cycle_pnl:.2f} FeesCycle: {cycle_total_fees:.2f} "
                        f"FundingCycle: {bot.cycle_funding:.2f}\n"
                    )
                    f.write("\n" + "-"*60 + "\n\n")

                print(
                    f"⚠️ {dt_str} | {sym:<8} | FORCE CLOSE (>{FORCE_CLOSE_DAYS}d) | "
                    f"PnL NET: ${net_cycle_pnl:,.2f} | Fees: ${cycle_total_fees:,.2f} | "
                    f"Funding: ${bot.cycle_funding:,.2f} | Wallet: ${wallet.balance:,.2f}"
                )

                bot.reset()
                refresh_cross_unrealized(wallet, bots, last_mark_prices)
                continue

        # -------------------------
        # 2. LOGIKA TRGOVANJA (PRODAJA/EXIT)
        # -------------------------
        if len(bot.positions) > 0:

            should_close = False
            exec_price = 0.0

            if SIDE == 'LONG':
                # Long izlazi kad je High > Target
                if high >= bot.target_profit_price:
                    should_close = True
                    exec_price = bot.target_profit_price
            else:
                # Short izlazi kad je Low < Target (pad cene)
                if low <= bot.target_profit_price:
                    should_close = True
                    exec_price = bot.target_profit_price

            if should_close:
                revenue = 0
                cost_val = bot.avg_price * bot.total_qty

                # GROSS PnL kalkulacija pre fee-ja
                if SIDE == 'LONG':
                    revenue = exec_price * bot.total_qty
                    gross_pnl = revenue - cost_val
                else: # SHORT
                    # Short PnL = (Entry - Exit) * Qty
                    gross_pnl = (bot.avg_price - exec_price) * bot.total_qty

                exit_notional = exec_price * bot.total_qty
                exit_fee = exit_notional * TAKER_FEE_RATE
                cycle_total_fees = bot.cycle_entry_fees + exit_fee
                net_cycle_pnl = gross_pnl - cycle_total_fees - bot.cycle_funding

                used_margin = bot.get_used_margin()
                # BUY/DCA fees su već skinuti sa walleta; ovde se skida SELL fee.
                wallet.release_funds(used_margin, gross_pnl, exit_fee)
                bot.last_close_time = dt_obj
                page = len(bot.positions)

                bot.stats_total_closes += 1
                if bot.current_cycle_start_time:
                    duration = dt_obj - bot.current_cycle_start_time
                    if duration > bot.stats_max_stuck_duration:
                        bot.stats_max_stuck_duration = duration

                # Isto kao gore: realizovan basket vise nije deo CROSS UPNL-a.
                saved_positions = bot.positions
                saved_qty = bot.total_qty
                bot.positions = []
                bot.total_qty = 0.0
                refresh_cross_unrealized(wallet, bots, last_mark_prices)
                bot.positions = saved_positions
                bot.total_qty = saved_qty

                log_line = f"LOG:{dt_str}:{sym}:CLOSE:{page}:{bot.total_qty:.4f}:AVG:{bot.avg_price:.2f}:EXIT:{exec_price:.2f}:{net_cycle_pnl:.2f}\n"
                with open(OUTPUT_FILE, 'a') as f:
                    f.write(log_line)
                    f.write("\n")
                    f.write(
                        f"Wallet: {wallet.balance:.2f} (Free: {wallet.get_free_balance():.2f}) "
                        f"PnL: {net_cycle_pnl:.2f} FeesCycle: {cycle_total_fees:.2f} "
                        f"FundingCycle: {bot.cycle_funding:.2f}\n"
                    )
                    f.write("\n" + "-"*60 + "\n\n")
                print(
                    f"🟢 {dt_str} | {sym:<8} | WIN {SIDE} P{page:<2} | Profit NET: ${net_cycle_pnl:,.2f} | "
                    f"Fees: ${cycle_total_fees:,.2f} | Funding: ${bot.cycle_funding:,.2f} | "
                    f"Wallet: ${wallet.balance:,.2f}"
                )
                bot.reset()
                refresh_cross_unrealized(wallet, bots, last_mark_prices)
                continue

        # -------------------------
        # 3. DOKUP (DCA)
        # -------------------------
        if len(bot.positions) > 0:
            should_dca = False
            buy_price = 0.0

            if bot.next_drop_price > 0:
                if SIDE == 'LONG':
                    # Long dokupuje na padu (Low < Drop Price)
                    if low <= bot.next_drop_price:
                        should_dca = True
                        buy_price = min(bot.next_drop_price, open_p)
                else:
                    # Short dokupuje na rastu (High > Drop Price)
                    if high >= bot.next_drop_price:
                        should_dca = True
                        buy_price = max(bot.next_drop_price, open_p)

            if should_dca:
                if not bot.check_dca_cooldown(dt_obj): continue

                invest_usd = bot.calculate_entry_amount(wallet, is_initial=False)
                cost_needed = invest_usd / LEVERAGE
                entry_fee = invest_usd * TAKER_FEE_RATE

                if wallet.lock_funds(cost_needed, entry_fee):
                    bot.cycle_entry_fees += entry_fee
                    qty = invest_usd / buy_price
                    bot.positions.append((buy_price, qty))
                    bot.total_qty += qty
                    total_val = sum(p*q for p,q in bot.positions)
                    bot.avg_price = total_val / bot.total_qty
                    bot.update_targets(buy_price)
                    bot.last_open_time = dt_obj
                    page = len(bot.positions)
                    refresh_cross_unrealized(wallet, bots, last_mark_prices)

                    log_line = f"LOG:{dt_str}:{sym}:DCA:{page}:{qty:.4f}:{buy_price:.2f}:AVG:{bot.avg_price:.2f}\n"
                    with open(OUTPUT_FILE, 'a') as f: f.write(log_line)
                    print(f"🔵 {dt_str} | {sym:<8} | DCA {SIDE} P{page:<2} | Price: ${buy_price:,.2f} | Free: ${wallet.get_free_balance():,.2f}")

        # -------------------------
        # 4. PRVI ULAZ (ENTRY)
        # -------------------------
        if len(bot.positions) == 0:
            if not bot.check_global_cooldown(dt_obj): continue

            fng_ok = True
            if FNG_ENABLED:
                d_str = str(dt_str).split(' ')[0]
                val = int(fng_history.get(d_str, 50))
                if val > FNG_MAX: fng_ok = False

            signal_ok = False
            exec_price = 0.0

            if SIDE == 'LONG':
                # Long ulaz: Low probija dno (Lowest Low)
                if low <= lowest_in_x:
                    signal_ok = True
                    exec_price = min(lowest_in_x, open_p)
            else:
                # Short ulaz: High probija vrh (Highest High)
                if high >= highest_in_x:
                    signal_ok = True
                    exec_price = max(highest_in_x, open_p)

            if fng_ok and signal_ok:
                invest_usd = bot.calculate_entry_amount(wallet, is_initial=True)
                cost_needed = invest_usd / LEVERAGE
                entry_fee = invest_usd * TAKER_FEE_RATE

                if wallet.lock_funds(cost_needed, entry_fee):
                    bot.cycle_entry_fees += entry_fee
                    qty = invest_usd / exec_price
                    bot.positions.append((exec_price, qty))
                    bot.total_qty = qty
                    bot.avg_price = exec_price
                    bot.initial_entry_price = exec_price
                    bot.update_targets(exec_price)
                    bot.last_open_time = dt_obj
                    bot.funding_last_time = dt_obj

                    bot.current_cycle_start_time = dt_obj
                    refresh_cross_unrealized(wallet, bots, last_mark_prices)

                    log_line = f"LOG:{dt_str}:{sym}:OPEN:1:{qty:.4f}:{exec_price:.2f}:AVG:{bot.avg_price:.2f}\n"
                    with open(OUTPUT_FILE, 'a') as f: f.write(log_line)

                    signal_val = lowest_in_x if SIDE == 'LONG' else highest_in_x
                    print(f"🔵 {dt_str} | {sym:<8} | NEW {SIDE} | Price: ${exec_price:,.2f} | Signal: {signal_val:.2f}")

    print("\n" + "="*80)
    print(f"🏁 KRAJ SIMULACIJE ({SIDE})")
    refresh_cross_unrealized(wallet, bots, last_mark_prices)
    total_value = wallet.balance + total_withdrawn
    total_result = total_value - INITIAL_PORTFOLIO_BALANCE

    print(f"💰 Start bankroll:      ${INITIAL_PORTFOLIO_BALANCE:,.2f}")
    print(f"💰 Kraj bankroll:       ${wallet.balance:,.2f}")
    print(f"💸 Ukupno povuceno:     ${total_withdrawn:,.2f} ({withdrawal_count} uspesnih meseci)")
    print(f"⏭️  Preskoceno povlacenje: {withdrawal_skipped_count} meseci (nije bilo dovoljno Free kapitala)")
    print(f"💳 Ukupno trading fee:  ${wallet.total_fees:,.2f} ({TAKER_FEE_RATE * 100:.4f}% taker po fillu)")
    print(
        f"💸 Funding net cost:    ${wallet.total_funding:,.2f} "
        f"(pozitivno=placeno, negativno=primljeno)"
    )
    print(f"💼 Kraj + povuceno:     ${total_value:,.2f}")
    print(f"📈 Ukupan net rezultat: ${total_result:,.2f} ({(total_value/INITIAL_PORTFOLIO_BALANCE - 1)*100:.2f}%)")
    print(f"📉 Promena bankrolla:   ${wallet.balance - INITIAL_PORTFOLIO_BALANCE:,.2f}")
    if MARGIN_TYPE == 'CROSS':
        cross_equity = wallet.balance + wallet.cross_unrealized_pnl
        print(f"🌐 CROSS unrealized PnL:${wallet.cross_unrealized_pnl:,.2f}")
        print(f"🌐 CROSS equity:        ${cross_equity:,.2f}")
        print(f"💀 CROSS liquidations:  {cross_liquidation_count}")
        print(f"💀 CROSS liq wallet loss:${cross_liquidation_loss_total:,.2f}")
    print("-" * 110)
    print(
        f"{'COIN':<10} | {'TOTAL CLOSES':<12} | {'MAX STUCK DAYS':<16} | "
        f"{'FUNDING %/Y':<12} | {'FUNDING NET':<14} | {'OPEN CYCLE FUNDING':<18}"
    )
    print("-" * 110)

    for sym, bot in bots.items():
        days_stuck = bot.stats_max_stuck_duration.total_seconds() / 86400
        print(
            f"{sym:<10} | {bot.stats_total_closes:<12} | {days_stuck:<16.2f} | "
            f"{get_funding_annual_pct(sym):<12.2f} | ${bot.stats_total_funding:<13.2f} | "
            f"${bot.cycle_funding:<17.2f}"
        )

    print("="*110)

if __name__ == "__main__":
    run()
