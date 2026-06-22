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

PORTFOLIO_ASSETS = []

print(f"\n✨ INICIJALIZACIJA BACKTEST-A...")

try:
    with open(CONFIG_FILE, 'r') as f:
        RAW_CONFIG = json.load(f)
    
    PORTFOLIO_ASSETS = RAW_CONFIG.get('assets', [])
    
    PRICE_CFG = RAW_CONFIG.get('price', {})
    LOOKBACK_PERIOD = PRICE_CFG.get('lookback', 60) 

    POSITION_CFG = RAW_CONFIG.get('position', {})

    lev1 = RAW_CONFIG.get('backtest', {}).get('leverage', 1)
    lev2 = POSITION_CFG.get('leverage', 1)
    LEVERAGE = max(lev1, lev2)
    
    # --- BITNO: ODREDJIVANJE SMERA (LONG ili SHORT) ---
    SIDE = POSITION_CFG.get('side', 'LONG').upper()
    # --------------------------------------------------

    # ISOLATED = likvidacija samo po margini te pozicije
    # CROSS    = pozicija koristi i slobodan wallet balance kao dodatni buffer
    MARGIN_TYPE = POSITION_CFG.get('type', 'ISOLATED').upper()
    if MARGIN_TYPE not in ('ISOLATED', 'CROSS'):
        print(f"⚠️ Nepoznat margin type '{MARGIN_TYPE}', koristim ISOLATED.")
        MARGIN_TYPE = 'ISOLATED'

    # Opcionalno: ako jednog dana hoces da ubacis maintenance margin npr. 0.004 = 0.4%
    # Ako ga nema u config-u, ostaje 0.0 da ne menja postojece rezultate osim CROSS logike.
    MAINTENANCE_MARGIN_RATE = float(POSITION_CFG.get('maintenanceMarginRate', 0.0))
    MAINTENANCE_MARGIN_RATE = max(0.0, MAINTENANCE_MARGIN_RATE)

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

    # --- FORCE CLOSE CONFIG ---
    # Ako je enabled=true, otvorena pozicija se zatvara po close ceni
    # kada trajanje ciklusa dostigne zadati broj dana.
    FORCE_CLOSE_CFG = RAW_CONFIG.get('force_close', {})
    FORCE_CLOSE_ENABLED = bool(FORCE_CLOSE_CFG.get('enabled', True))
    FORCE_CLOSE_DAYS = int(FORCE_CLOSE_CFG.get('days', 120))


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

    def get_free_balance(self):
        return self.balance - self.locked_margin

    def lock_funds(self, amount):
        if self.get_free_balance() >= amount:
            self.locked_margin += amount
            return True
        return False

    def release_funds(self, amount, pnl):
        self.locked_margin -= amount
        self.balance += pnl
        if self.locked_margin < 0: self.locked_margin = 0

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

    def get_unrealized_pnl(self, price):
        if len(self.positions) == 0 or self.total_qty <= 0:
            return 0.0

        if SIDE == 'LONG':
            return (price - self.avg_price) * self.total_qty
        else:  # SHORT
            return (self.avg_price - price) * self.total_qty

    def get_liquidation_data(self, wallet_obj, adverse_price):
        """
        Vraca podatke za likvidaciju.

        ISOLATED:
            Stara logika - likvidacija je na avg_price +/- 1/leverage.

        CROSS:
            Pozicija prvo trosi svoju marginu, pa slobodan wallet balance.
            Ne dira marginu drugih otvorenih pozicija, jer je u ovom backtester-u
            locked_margin vec rezervisana po pozicijama/botovima.
        """
        used_margin = self.get_used_margin()

        if len(self.positions) == 0 or self.total_qty <= 0:
            return {
                'is_liquidated': False,
                'liq_price': 0.0,
                'margin_lost': 0.0,
                'adverse_loss': 0.0,
                'free_buffer': 0.0,
                'mode': MARGIN_TYPE,
            }

        if MARGIN_TYPE == 'ISOLATED':
            if SIDE == 'LONG':
                liq_price = self.avg_price * (1 - (1 / LEVERAGE))
                if LEVERAGE == 1:
                    liq_price = 0.0001
                is_liquidated = adverse_price <= liq_price
            else:  # SHORT
                liq_price = self.avg_price * (1 + (1 / LEVERAGE))
                is_liquidated = adverse_price >= liq_price

            return {
                'is_liquidated': is_liquidated,
                'liq_price': liq_price,
                'margin_lost': used_margin if is_liquidated else 0.0,
                'adverse_loss': max(0.0, -self.get_unrealized_pnl(adverse_price)),
                'free_buffer': 0.0,
                'mode': 'ISOLATED',
            }

        # CROSS: pozicija koristi svoju marginu + slobodan wallet balance.
        free_buffer = max(0.0, wallet_obj.get_free_balance())
        available_equity = used_margin + free_buffer

        # Jednostavan maintenance model: default 0.0, jer ga nemas u config-u.
        # Ako dodas "maintenanceMarginRate" u position, smanjuje buffer pre likvidacije.
        position_value_at_adverse = adverse_price * self.total_qty
        maintenance_margin = position_value_at_adverse * MAINTENANCE_MARGIN_RATE
        max_loss_before_liq = max(0.0, available_equity - maintenance_margin)

        adverse_loss = max(0.0, -self.get_unrealized_pnl(adverse_price))

        if SIDE == 'LONG':
            # Ako je teorijska CROSS likvidacija ispod nule, pozicija prakticno
            # ne moze biti likvidirana samo padom tog coina na 0.
            raw_liq_price = self.avg_price - (max_loss_before_liq / self.total_qty)
            liq_price = max(0.0, raw_liq_price)
        else:  # SHORT
            raw_liq_price = self.avg_price + (max_loss_before_liq / self.total_qty)
            liq_price = raw_liq_price

        # Ovo je bitnije od samog poredjenja cena, jer kod LONG-a teorijska
        # cross likvidacija moze biti negativna ako wallet ima ogroman buffer.
        is_liquidated = adverse_loss >= max_loss_before_liq

        return {
            'is_liquidated': is_liquidated,
            'liq_price': liq_price,
            # U cross-u gubis pozicionu marginu + slobodan buffer koji ju je branio.
            # Ne pustamo da balance ode ispod nule.
            'margin_lost': min(wallet_obj.balance, max_loss_before_liq) if is_liquidated else 0.0,
            'adverse_loss': adverse_loss,
            'free_buffer': free_buffer,
            'mode': 'CROSS',
        }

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
            data = []
            with open(fpath, 'r', encoding='utf-8') as f:
                f.readline()
                for line in f:
                    parts = line.strip().split(',')
                    if len(parts) >= 7: data.append(parts[:7])
            
            df = pd.DataFrame(data, columns=['unix', 'date', 'symbol', 'open', 'high', 'low', 'close'])
            
            # ČIŠĆENJE
            df['unix'] = pd.to_numeric(df['unix'], errors='coerce')
            df.dropna(subset=['unix'], inplace=True)
            
            median_ts = df['unix'].median()
            divisor = 1.0
            if median_ts > 1e14: divisor = 1000000.0 
            elif median_ts > 1e11: divisor = 1000.0  
            df['unix'] = df['unix'] / divisor
            
            df = df[ (df['unix'] > 1500000000) & (df['unix'] < 2000000000) ]
            
            ts_seconds = df['unix'].astype(int)
            df['datetime'] = pd.to_datetime(ts_seconds, unit='s')
            cols_to_float = ['open', 'high', 'low', 'close']
            df[cols_to_float] = df[cols_to_float].astype(float)
            df['symbol'] = sym

            df = df.sort_values('datetime', ascending=True).reset_index(drop=True)
            
            # --- LOOKBACK CALCULATIONS ---
            # Za LONG nam treba najnizi LOW
            df['lowest_low'] = df['low'].rolling(window=LOOKBACK_PERIOD).min().shift(1)
            # Za SHORT nam treba najvisi HIGH
            df['highest_high'] = df['high'].rolling(window=LOOKBACK_PERIOD).max().shift(1)
            
            df['date_str'] = df['datetime'].dt.strftime('%Y-%m-%d %H:%M:%S')

            df.dropna(subset=['lowest_low', 'highest_high'], inplace=True)

            df = df[['datetime', 'symbol', 'open', 'high', 'low', 'close', 'date_str', 'lowest_low', 'highest_high']]
            dfs.append(df)
            print(f"   ✅ {sym}: {len(df)} redova (Spreman)")
            
        except Exception as e:
            print(f"   ❌ Greška {sym}: {e}")
            
    if not dfs: return []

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
    bots = {}
    for asset in PORTFOLIO_ASSETS:
        bots[asset['symbol']] = BotInstance(asset['symbol'])
    
    with open(OUTPUT_FILE, 'w') as f:
        f.write(f"LOG: PORTFOLIO RUN | SIDE: {SIDE} | Lev: x{LEVERAGE} | Mode: {MARGIN_TYPE} | LOOKBACK: {LOOKBACK_PERIOD}m | RATE: {COMPOUND_RATE}\n")
        f.write(f"Assets: {[a['symbol'] for a in PORTFOLIO_ASSETS]}\n")
        f.write("=" * 70 + "\n\n")
    
    print("\n" + "="*80)
    print(f"🚀 PORTFOLIO START | SIDE: {SIDE} | BALANCE: ${wallet.balance:,.2f} | RATE: {COMPOUND_RATE}")
    print("="*80 + "\n")

    for evt in events:
        sym = evt['s']
        bot = bots.get(sym)
        if not bot: continue
        
        dt_obj = evt['t']
        dt_str = evt['d']
        open_p = evt['o']
        high = evt['h']
        low = evt['l']
        close_p = evt['c']
        lowest_in_x = evt['min_x']
        highest_in_x = evt['max_x'] # Za Short

        # -------------------------
        # 1. LIKVIDACIJA CHECK
        # -------------------------
        if len(bot.positions) > 0:
            entry = bot.avg_price
            adverse_price = low if SIDE == 'LONG' else high
            liq_data = bot.get_liquidation_data(wallet, adverse_price)

            if liq_data['is_liquidated']:
                used_margin = bot.get_used_margin()
                margin_lost = liq_data['margin_lost']
                wallet.release_funds(used_margin, -margin_lost)
                bot.last_liq_time = dt_obj
                
                if bot.current_cycle_start_time:
                    duration = dt_obj - bot.current_cycle_start_time
                    if duration > bot.stats_max_stuck_duration:
                        bot.stats_max_stuck_duration = duration

                log_line = (
                    f"LOG:{dt_str}:{sym}:LIQUIDATED_{liq_data['mode']}"
                    f":Lost {margin_lost:.2f}"
                    f":AVG:{entry:.2f}"
                    f":LIQ:{liq_data['liq_price']:.2f}"
                    f":ADVERSE:{adverse_price:.2f}"
                    f":FREE_BUFFER:{liq_data['free_buffer']:.2f}\n"
                )
                with open(OUTPUT_FILE, 'a') as f: 
                    f.write(log_line)
                    f.write("\n" + "-"*60 + "\n")
                print(
                    f"💀 {dt_str} | {sym:<8} | LIQUIDATED {liq_data['mode']} 💥 "
                    f"| Lost: -${margin_lost:,.2f} | Liq: ${liq_data['liq_price']:,.2f} "
                    f"| Wallet: ${wallet.balance:,.2f}"
                )
                bot.reset()
                continue
        
        # -------------------------
        # 1.5. FORCE CLOSE (TIME LIMIT IZ CONFIG-A)
        # -------------------------
        if FORCE_CLOSE_ENABLED and len(bot.positions) > 0 and bot.current_cycle_start_time:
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
                    pnl = revenue - cost_val
                else: # SHORT
                    pnl = (bot.avg_price - exec_price) * bot.total_qty

                used_margin = bot.get_used_margin()
                wallet.release_funds(used_margin, pnl)
                
                bot.last_close_time = dt_obj
                bot.stats_total_closes += 1
                
                # Update statistike najduzeg trejda
                if duration > bot.stats_max_stuck_duration:
                    bot.stats_max_stuck_duration = duration

                log_line = f"LOG:{dt_str}:{sym}:FORCE_CLOSE_TIME:{len(bot.positions)}:{bot.total_qty:.4f}:AVG:{bot.avg_price:.2f}:EXIT:{exec_price:.2f}:{pnl:.2f}\n"
                with open(OUTPUT_FILE, 'a') as f: 
                    f.write(log_line)
                    f.write(f"Wallet: {wallet.balance:.2f} (Free: {wallet.get_free_balance():.2f}) PnL: {pnl:.2f}\n")
                    f.write("\n" + "-"*60 + "\n\n")
                
                print(f"⚠️ {dt_str} | {sym:<8} | FORCE CLOSE (>{FORCE_CLOSE_DAYS}d) | PnL: ${pnl:,.2f} | Wallet: ${wallet.balance:,.2f}")
                
                bot.reset()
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
                
                # PnL kalkulacija
                if SIDE == 'LONG':
                    revenue = exec_price * bot.total_qty
                    pnl = revenue - cost_val
                else: # SHORT
                    # Short PnL = (Entry - Exit) * Qty
                    pnl = (bot.avg_price - exec_price) * bot.total_qty

                used_margin = bot.get_used_margin()
                wallet.release_funds(used_margin, pnl)
                bot.last_close_time = dt_obj
                page = len(bot.positions)
                
                bot.stats_total_closes += 1
                if bot.current_cycle_start_time:
                    duration = dt_obj - bot.current_cycle_start_time
                    if duration > bot.stats_max_stuck_duration:
                        bot.stats_max_stuck_duration = duration

                log_line = f"LOG:{dt_str}:{sym}:CLOSE:{page}:{bot.total_qty:.4f}:AVG:{bot.avg_price:.2f}:EXIT:{exec_price:.2f}:{pnl:.2f}\n"
                with open(OUTPUT_FILE, 'a') as f: 
                    f.write(log_line)
                    f.write("\n")
                    f.write(f"Wallet: {wallet.balance:.2f} (Free: {wallet.get_free_balance():.2f}) PnL: {pnl:.2f}\n")
                    f.write("\n" + "-"*60 + "\n\n")
                print(f"🟢 {dt_str} | {sym:<8} | WIN {SIDE} P{page:<2} | Profit: +${pnl:,.2f} | Wallet: ${wallet.balance:,.2f}")
                bot.reset()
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
                
                if wallet.lock_funds(cost_needed):
                    qty = invest_usd / buy_price
                    bot.positions.append((buy_price, qty))
                    bot.total_qty += qty
                    total_val = sum(p*q for p,q in bot.positions)
                    bot.avg_price = total_val / bot.total_qty
                    bot.update_targets(buy_price)
                    bot.last_open_time = dt_obj
                    page = len(bot.positions)
                    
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
                
                if wallet.lock_funds(cost_needed):
                    qty = invest_usd / exec_price
                    bot.positions.append((exec_price, qty))
                    bot.total_qty = qty
                    bot.avg_price = exec_price
                    bot.initial_entry_price = exec_price
                    bot.update_targets(exec_price)
                    bot.last_open_time = dt_obj
                    
                    bot.current_cycle_start_time = dt_obj
                    
                    log_line = f"LOG:{dt_str}:{sym}:OPEN:1:{qty:.4f}:{exec_price:.2f}:AVG:{bot.avg_price:.2f}\n"
                    with open(OUTPUT_FILE, 'a') as f: f.write(log_line)
                    
                    signal_val = lowest_in_x if SIDE == 'LONG' else highest_in_x
                    print(f"🔵 {dt_str} | {sym:<8} | NEW {SIDE} | Price: ${exec_price:,.2f} | Signal: {signal_val:.2f}")

    print("\n" + "="*80)
    print(f"🏁 KRAJ SIMULACIJE ({SIDE})")
    print(f"💰 Start: ${INITIAL_PORTFOLIO_BALANCE:,.2f}")
    print(f"💰 Kraj:  ${wallet.balance:,.2f}")
    print(f"📈 Profit: ${wallet.balance - INITIAL_PORTFOLIO_BALANCE:,.2f} ({(wallet.balance/INITIAL_PORTFOLIO_BALANCE - 1)*100:.2f}%)")
    print("-" * 80)
    print(f"{'COIN':<10} | {'TOTAL CLOSES':<15} | {'MAX STUCK DAYS':<20}")
    print("-" * 80)
    
    for sym, bot in bots.items():
        days_stuck = bot.stats_max_stuck_duration.total_seconds() / 86400
        print(f"{sym:<10} | {bot.stats_total_closes:<15} | {days_stuck:.2f} days")
    
    print("="*80)

if __name__ == "__main__":
    run()