import { useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import WebApp from '@twa-dev/sdk';
import { Coins, ArrowDownLeft, ArrowUpRight, CheckCircle2, Star } from 'lucide-react';
import { api } from '../api/client';
import type { CryptoConfig, WithdrawMethod, WithdrawResult } from '../types/app';
import { useLoad } from '../hooks/useLoad';
import { Chip, ErrorBox, Loader, PageTitle, fmtLev, haptic } from '../components/ui';

// Пополнение — только звёздами (правила Telegram для цифровых товаров).
// Вывод — в GRAM (TON): через @CryptoBot или на свой кошелёк. Вывод звёздами — в чате с ботом.

type Tab = 'deposit' | 'withdraw';

const mockConfig: CryptoConfig = {
  enabled: true,
  deposit_enabled: false,
  network: 'testnet',
  balance: 955,
  rates: {},
  rates_out: { TON: 60, TON_CB: 62 },
  stars: { in: 1, out: 2.1, presets: [25, 50, 100, 500], max: 10000, out_min: 50 },
  withdraw: { min_lev: 100, fee_pct: 0, decimals: { TON: 3 }, saved: { stars: '@Nikita_Kovalevsk', ton: null, cryptobot: null } },
};

const TON = /^(EQ|UQ|kQ|0Q)[A-Za-z0-9_-]{46}$|^-?\d+:[0-9a-fA-F]{64}$/;

function Segmented<T extends string>({ value, options, onChange }: { value: T; options: [T, string][]; onChange: (v: T) => void }) {
  return (
    <div className="flex rounded-xl border border-white/[0.06] bg-ink-900 p-1">
      {options.map(([v, label]) => (
        <button
          key={v}
          onClick={() => { haptic(); onChange(v); }}
          className={`flex-1 rounded-lg py-2 text-sm font-semibold transition ${value === v ? 'bg-gold-500/15 text-gold-300' : 'text-ink-400'}`}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

/* ---------------- Пополнение звёздами ---------------- */

function Deposit({ cfg, onPaid }: { cfg: CryptoConfig; onPaid: () => void }) {
  const rate = cfg.stars?.in ?? 1;
  const presets = cfg.stars?.presets ?? [25, 50, 100, 500];
  const max = cfg.stars?.max ?? 10000;
  const [stars, setStars] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [paid, setPaid] = useState<{ stars: number; lev: number } | null>(null);

  const n = parseInt(stars || '0', 10) || 0;
  const lev = Math.floor(n * rate + 1e-9);
  const tooBig = n > max;

  const pay = async () => {
    setBusy(true);
    setError(null);
    try {
      if (import.meta.env.DEV) {
        setPaid({ stars: n, lev });
        return;
      }
      const inv = await api.crypto.starsInvoice(n);
      WebApp.openInvoice(inv.url, (status) => {
        if (status === 'paid') {
          setPaid({ stars: inv.stars, lev: inv.lev });
          try { WebApp.HapticFeedback.notificationOccurred('success'); } catch { /* вне Telegram */ }
          // бот начисляет Lev по successful_payment — обновим баланс чуть позже
          window.setTimeout(onPaid, 1500);
        } else if (status === 'failed') {
          setError('Оплата не прошла. Попробуй ещё раз.');
        }
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (paid) {
    return (
      <div className="card-gold p-5 text-center">
        <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-full bg-ink-950/60">
          <CheckCircle2 size={30} className="text-emerald-300" />
        </div>
        <div className="mt-3 text-lg font-bold">Пополнение зачислено!</div>
        <div className="tabular mt-2 text-2xl font-extrabold">
          {paid.stars} ⭐ → <span className="gold-text">{fmtLev(paid.lev)} Lev</span>
        </div>
        <button onClick={() => { setPaid(null); setStars(''); }} className="btn-ghost mt-4 w-full">
          Новое пополнение
        </button>
      </div>
    );
  }

  return (
    <div className="card p-4">
      <div className="label mb-2">Сколько звёзд потратить</div>
      <input
        inputMode="numeric"
        value={stars}
        onChange={(e) => setStars(e.target.value.replace(/\D/g, ''))}
        placeholder="например, 100"
        className={`tabular w-full rounded-xl border bg-ink-950/70 px-4 py-3 text-xl font-bold outline-none placeholder:text-ink-600 focus:border-gold-500/60 ${tooBig ? 'border-rose-400/50' : 'border-white/10'}`}
      />
      <div className="mt-2 flex flex-wrap gap-2">
        {presets.map((p) => (
          <button key={p} onClick={() => { haptic(); setStars(String(p)); }} className="rounded-lg border border-white/10 px-3 py-1.5 text-xs font-semibold text-ink-300 active:bg-white/5">
            {p} ⭐
          </button>
        ))}
      </div>
      <div className="mt-4 flex items-center justify-between rounded-xl bg-ink-950/60 px-4 py-3">
        <span className="text-sm text-ink-300">Получишь</span>
        <span className="tabular text-lg font-extrabold"><span className="gold-text">{fmtLev(lev)}</span> <span className="text-sm text-gold-400">Lev</span></span>
      </div>
      <div className="mt-2 text-[11px] text-ink-400">Курс: 1 ⭐ → {rate} Lev</div>
      {tooBig && <p className="mt-2 text-[11px] text-rose-300">Максимум {max} ⭐ за раз</p>}
      {error && <p className="mt-2 text-[11px] text-rose-300">{error}</p>}
      <button disabled={busy || n < 1 || lev < 1 || tooBig} onClick={pay} className="btn-gold mt-4 w-full disabled:opacity-40">
        <Star size={16} /> {busy ? 'Открываю оплату…' : `Оплатить ${n || ''} ⭐`.trim()}
      </button>
      <p className="mt-2 text-center text-[11px] text-ink-400">
        Нет звёзд? Купи их в Telegram или за GRAM (TON) на fragment.com.
      </p>
    </div>
  );
}

/* ---------------- Вывод: звёзды или GRAM (TON) ---------------- */

const TG_USERNAME = /^(?:https?:\/\/)?(?:t\.me\/)?@?[A-Za-z][A-Za-z0-9_]{3,31}\/?$/;

const METHODS: { id: WithdrawMethod; icon: string; title: string; sub: string }[] = [
  { id: 'cryptobot', icon: '🤖', title: 'В @CryptoBot · моментально', sub: 'GRAM приходит сразу на твой Telegram' },
  { id: 'ton', icon: '💎', title: 'На свой кошелёк · до 3 часов', sub: 'Tonkeeper, Telegram Wallet и др. Отправим в течение 3 часов' },
];

function Withdraw({ cfg, onBalance }: { cfg: CryptoConfig; onBalance: (b: number) => void }) {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [method, setMethod] = useState<WithdrawMethod>(params.get('m') === 'own' ? 'ton' : 'cryptobot');
  const [address, setAddress] = useState(cfg.withdraw.saved.ton || '');
  const [starsAcc, setStarsAcc] = useState(cfg.withdraw.saved.stars || '');
  const [starsN, setStarsN] = useState('');
  const [lev, setLev] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<WithdrawResult | null>(null);

  const levNum = parseInt(lev || '0', 10) || 0;
  const dec = cfg.withdraw.decimals.TON ?? 3;
  const outRate = (method === 'cryptobot' ? cfg.rates_out?.TON_CB : undefined) ?? cfg.rates_out?.TON ?? 60;
  const out = Math.floor(((levNum * (1 - cfg.withdraw.fee_pct / 100)) / outRate) * 10 ** dec + 1e-9) / 10 ** dec;
  const addrOk = method === 'cryptobot' || TON.test(address.trim());
  const levErr =
    lev === '' ? null : levNum < cfg.withdraw.min_lev ? `Минимум ${cfg.withdraw.min_lev} Lev` : levNum > cfg.balance ? 'Больше, чем на балансе' : null;
  const cbOff = method === 'cryptobot' && !cfg.enabled;

  // звёзды
  const isStars = method === 'stars';
  const starRate = cfg.stars?.out ?? 1.7;
  const starMin = cfg.stars?.out_min ?? 50;
  const starsNum = parseInt(starsN || '0', 10) || 0;
  const starsCost = Math.ceil(starsNum * starRate - 1e-9);
  const starsMax = Math.floor(cfg.balance / starRate + 1e-9);
  const accOk = TG_USERNAME.test(starsAcc.trim());
  const starsErr =
    starsN === '' ? null : starsNum < starMin ? `Минимум ${starMin} ⭐` : starsCost > cfg.balance ? 'Не хватает Lev на балансе' : null;

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = isStars
        ? import.meta.env.DEV
          ? { id: 8, lev: starsCost, asset: '⭐', amount: String(starsNum), method, destination: starsAcc, queue_position: 1, balance: cfg.balance - starsCost }
          : await api.crypto.withdraw({ method: 'stars', lev: 0, stars: starsNum, address: starsAcc.trim() })
        : import.meta.env.DEV
          ? { id: 7, lev: levNum, asset: 'TON' as const, amount: out.toFixed(dec), method, destination: method === 'cryptobot' ? '@CryptoBot' : address, queue_position: 1, balance: cfg.balance - levNum }
          : await api.crypto.withdraw({ method, lev: levNum, address: method === 'cryptobot' ? undefined : address.trim() });
      setDone(res);
      onBalance(res.balance);
      try { WebApp.HapticFeedback.notificationOccurred('success'); } catch { /* вне Telegram */ }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (done) {
    return (
      <div className="card-gold p-5 text-center">
        <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-full bg-ink-950/60">
          <CheckCircle2 size={30} className="text-emerald-300" />
        </div>
        <div className="mt-3 text-lg font-bold">Заявка #{done.id} создана</div>
        <div className="tabular mt-2 text-2xl font-extrabold">
          {fmtLev(done.lev)} Lev → <span className="gold-text">{done.amount} {done.method === 'stars' ? '⭐' : 'TON'}</span>
        </div>
        <div className="mt-2 break-all text-xs text-ink-400">Куда: {done.destination}</div>
        {done.status === 'paid' ? (
          <>
            <div className="mt-3"><Chip tone="ok">✅ Выплачено</Chip></div>
            <p className="mt-3 text-xs text-ink-400">GRAM уже в @CryptoBot — проверь кошелёк.</p>
          </>
        ) : done.status === 'delayed' ? (
          <>
            <div className="mt-3"><Chip tone="wait">🛠 Технические работы</Chip></div>
            <p className="mt-3 text-xs text-ink-300">
              Извините, у нас технические работы. Выплата придёт чуть позже — Lev уже зарезервированы,
              бот пришлёт уведомление, как только GRAM будут отправлены.
            </p>
          </>
        ) : (
          <>
            <div className="mt-3"><Chip tone="wait">⏳ Место в очереди: {done.queue_position}</Chip></div>
            <p className="mt-3 text-xs text-ink-400">
              {done.method === 'ton' ? 'Отправим в течение 3 часов. ' : ''}Бот пришлёт уведомление, когда выплата будет отправлена.
            </p>
          </>
        )}
        <button onClick={() => navigate('/wallet?tab=withdrawals')} className="btn-gold mt-4 w-full">Смотреть статус</button>
        <button onClick={() => { setDone(null); setLev(''); setStarsN(''); }} className="btn-ghost mt-2 w-full">Новый вывод</button>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <div className="card p-4">
        <div className="mb-2 flex items-center justify-between">
          <div className="label">Куда вывести</div>
          <button onClick={() => { haptic(); navigate('/requisites?tab=withdraw'); }} className="text-xs font-semibold text-gold-400">
            🔐 Реквизиты →
          </button>
        </div>
        <div className="space-y-2">
          {METHODS.map((m) => (
            <button
              key={m.id}
              onClick={() => { haptic(); setMethod(m.id); setError(null); }}
              className={`flex w-full items-center gap-3 rounded-xl border px-3 py-3 text-left transition ${method === m.id ? 'border-gold-500/60 bg-gold-500/10' : 'border-white/[0.06] bg-ink-950/40'}`}
            >
              <span className="text-xl">{m.icon}</span>
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-semibold">{m.title}</span>
                <span className="block text-[11px] text-ink-400">{m.sub}</span>
              </span>
              <span className={`h-4 w-4 shrink-0 rounded-full border-2 ${method === m.id ? 'border-gold-400 bg-gold-400' : 'border-ink-600'}`} />
            </button>
          ))}
        </div>

        {isStars && (
          <div className="mt-3">
            <div className="mb-1 text-[11px] text-ink-400">
              Аккаунт Telegram, на который придут звёзды
              {cfg.withdraw.saved.stars && starsAcc === cfg.withdraw.saved.stars ? ' · из реквизитов' : ''}
            </div>
            <input
              value={starsAcc}
              onChange={(e) => setStarsAcc(e.target.value.replace(/\s/g, ''))}
              spellCheck={false}
              autoCapitalize="off"
              placeholder="@username"
              className={`w-full rounded-xl border bg-ink-950/70 px-3 py-2.5 font-mono text-[14px] outline-none placeholder:text-ink-600 focus:border-gold-500/60 ${starsAcc && !accOk ? 'border-rose-400/50' : 'border-white/10'}`}
            />
            {starsAcc && !accOk && <p className="mt-1 text-[11px] text-rose-300">Укажи username, например @username</p>}
          </div>
        )}

        {method === 'cryptobot' && (
          <p className="mt-3 text-[11px] text-gold-300">⚠️ Открой @CryptoBot и нажми «Старт», иначе перевод не дойдёт.</p>
        )}

        {method === 'ton' && (
          <div className="mt-3">
            <div className="mb-1 text-[11px] text-ink-400">
              Адрес в сети TON (начинается с UQ или EQ)
              {cfg.withdraw.saved.ton && address === cfg.withdraw.saved.ton ? ' · из реквизитов' : ''}
            </div>
            <textarea
              rows={2}
              value={address}
              onChange={(e) => setAddress(e.target.value.replace(/\s/g, ''))}
              spellCheck={false}
              autoCapitalize="off"
              placeholder="UQ…"
              className={`w-full resize-none rounded-xl border bg-ink-950/70 px-3 py-2.5 font-mono text-[13px] outline-none placeholder:text-ink-600 focus:border-gold-500/60 ${address && !addrOk ? 'border-rose-400/50' : 'border-white/10'}`}
            />
            {address && !addrOk && <p className="mt-1 text-[11px] text-rose-300">Это не похоже на адрес TON</p>}
          </div>
        )}
      </div>

      {isStars ? (
      <div className="card p-4">
        <div className="flex items-center justify-between">
          <div className="label">Сколько звёзд</div>
          <button onClick={() => { haptic(); setStarsN(String(starsMax)); }} className="text-xs font-semibold text-gold-400">Максимум: {starsMax} ⭐</button>
        </div>
        <input
          inputMode="numeric"
          value={starsN}
          onChange={(e) => setStarsN(e.target.value.replace(/\D/g, ''))}
          placeholder={`от ${starMin}`}
          className={`tabular mt-2 w-full rounded-xl border bg-ink-950/70 px-4 py-3 text-xl font-bold outline-none placeholder:text-ink-600 focus:border-gold-500/60 ${starsErr ? 'border-rose-400/50' : 'border-white/10'}`}
        />
        <div className="mt-2 flex flex-wrap gap-2">
          {[50, 100, 250, 500].map((p) => (
            <button key={p} onClick={() => { haptic(); setStarsN(String(p)); }} className="rounded-lg border border-white/10 px-3 py-1.5 text-xs font-semibold text-ink-300 active:bg-white/5">
              {p} ⭐
            </button>
          ))}
        </div>
        <div className="mt-4 flex items-center justify-between rounded-xl bg-ink-950/60 px-4 py-3">
          <span className="text-sm text-ink-300">Спишется</span>
          <span className="tabular text-lg font-extrabold"><span className="gold-text">{fmtLev(starsNum > 0 ? starsCost : 0)}</span> <span className="text-sm text-gold-400">Lev</span></span>
        </div>
        <div className="mt-2 text-[11px] text-ink-400">Курс вывода: {starRate} Lev → 1 ⭐ · минимум {starMin} ⭐</div>
        {starsErr && <p className="mt-2 text-[11px] text-rose-300">{starsErr}</p>}
        {error && <p className="mt-2 text-[11px] text-rose-300">{error}</p>}
        <button disabled={busy || !starsNum || !!starsErr || !accOk} onClick={submit} className="btn-gold mt-4 w-full disabled:opacity-40">
          <ArrowUpRight size={16} /> {busy ? 'Создаю заявку…' : `Вывести ${starsNum || ''} ⭐`.trim()}
        </button>
        <p className="mt-2 text-center text-[11px] text-ink-400">Lev спишутся сразу. Звёзды придут после обработки заявки. Если её отклонят — Lev вернутся.</p>
      </div>
      ) : (
      <div className="card p-4">
        <div className="flex items-center justify-between">
          <div className="label">Сумма в Lev</div>
          <button onClick={() => { haptic(); setLev(String(cfg.balance)); }} className="text-xs font-semibold text-gold-400">Всё: {fmtLev(cfg.balance)}</button>
        </div>
        <input
          inputMode="numeric"
          value={lev}
          onChange={(e) => setLev(e.target.value.replace(/\D/g, ''))}
          placeholder={`от ${cfg.withdraw.min_lev}`}
          className={`tabular mt-2 w-full rounded-xl border bg-ink-950/70 px-4 py-3 text-xl font-bold outline-none placeholder:text-ink-600 focus:border-gold-500/60 ${levErr ? 'border-rose-400/50' : 'border-white/10'}`}
        />
        <div className="mt-4 flex items-center justify-between rounded-xl bg-ink-950/60 px-4 py-3">
          <span className="text-sm text-ink-300">Получишь</span>
          <span className="tabular text-lg font-extrabold"><span className="gold-text">{levNum > 0 ? out.toFixed(dec) : '0'}</span> <span className="text-sm text-gold-400">TON</span></span>
        </div>
        <div className="mt-2 text-[11px] text-ink-400">
          Курс вывода: {outRate} Lev → 1 GRAM{cfg.withdraw.fee_pct ? ` · комиссия ${cfg.withdraw.fee_pct}%` : ''} · обновляется в 9:00 МСК
        </div>
        {levErr && <p className="mt-2 text-[11px] text-rose-300">{levErr}</p>}
        {cbOff && <p className="mt-2 text-[11px] text-rose-300">Вывод в @CryptoBot временно недоступен — выбери свой кошелёк.</p>}
        {error && <p className="mt-2 text-[11px] text-rose-300">{error}</p>}
        <button disabled={busy || cbOff || !levNum || !!levErr || !addrOk || out <= 0} onClick={submit} className="btn-gold mt-4 w-full disabled:opacity-40">
          <ArrowUpRight size={16} /> {busy ? 'Создаю заявку…' : 'Вывести'}
        </button>
        <p className="mt-2 text-center text-[11px] text-ink-400">Lev спишутся сразу. Если заявку отклонят — вернутся на баланс.</p>
      </div>
      )}
    </div>
  );
}

/* ---------------- Страница ---------------- */

export default function CryptoPage() {
  const [params, setParams] = useSearchParams();
  const tab: Tab = params.get('tab') === 'withdraw' ? 'withdraw' : 'deposit';
  const { data, error, loading, reload } = useLoad(api.crypto.config, mockConfig);
  const [balance, setBalance] = useState<number | null>(null);

  if (loading) return <Loader />;
  if (error || !data) return <div className="p-4"><ErrorBox message={error || ''} onRetry={reload} /></div>;

  const cfg: CryptoConfig = { ...data, balance: balance ?? data.balance };
  const refresh = () => { setBalance(null); reload(); };

  return (
    <div className="page-transition p-4">
      <PageTitle
        icon={<Coins size={22} />}
        title="Пополнение / вывод"
        right={data.network !== 'mainnet' ? <Chip tone="info">тестовая сеть</Chip> : undefined}
      />

      <div className="card-gold mb-4 flex items-end justify-between p-4">
        <div>
          <div className="label">Баланс</div>
          <div className="tabular mt-1 text-3xl font-extrabold">
            <span className="gold-text">{fmtLev(cfg.balance)}</span>
            <span className="ml-1.5 text-base font-semibold text-gold-400">Lev</span>
          </div>
        </div>
      </div>

      {/* Курс */}
      <div className="card mb-4 overflow-hidden">
        <div className="grid grid-cols-3 border-b border-white/[0.06] px-4 py-2 text-[11px] font-semibold uppercase tracking-[0.1em] text-ink-400">
          <span>Курс</span>
          <span className="text-center text-emerald-300/80">Покупка</span>
          <span className="text-right text-rose-300/80">Вывод</span>
        </div>
        <div className="tabular grid grid-cols-3 px-4 py-2 text-sm">
          <span className="text-ink-300">⭐ 1 Star</span>
          <span className="text-center font-semibold text-emerald-300">+{data.stars?.in ?? '—'} Lev</span>
          <span className="text-right text-ink-600">—</span>
        </div>
        <div className="tabular grid grid-cols-3 px-4 py-2 text-sm">
          <span className="text-ink-300">🤖 1 GRAM</span>
          <span className="text-center text-[11px] text-ink-400">@CryptoBot · сразу</span>
          <span className="text-right font-semibold text-rose-300">−{data.rates_out?.TON_CB ?? data.rates_out?.TON ?? '—'} Lev</span>
        </div>
        <div className="tabular grid grid-cols-3 px-4 py-2 text-sm">
          <span className="text-ink-300">💎 1 GRAM</span>
          <span className="text-center text-[11px] text-ink-400">кошелёк · до 3 ч</span>
          <span className="text-right font-semibold text-rose-300">−{data.rates_out?.TON ?? '—'} Lev</span>
        </div>
        <p className="border-t border-white/[0.06] px-4 py-2 text-[11px] text-ink-400">
          ⭐ Пополнение — Telegram Stars. 💎 Вывод — GRAM (TON).
          <br />⭐ → Lev — курс фиксированный. Курс вывода Lev → GRAM обновляется каждый день в 9:00 МСК (обычно меняется на 1–3 ₽ на вывод).
        </p>
      </div>

      <div className="mb-4">
        <Segmented<Tab>
          value={tab}
          options={[['deposit', 'Пополнить ⭐'], ['withdraw', 'Вывести']]}
          onChange={(t) => setParams({ tab: t }, { replace: true })}
        />
      </div>

      {tab === 'deposit' ? <Deposit cfg={cfg} onPaid={refresh} /> : <Withdraw cfg={cfg} onBalance={setBalance} />}

      <p className="mt-5 px-1 text-center text-[11px] text-ink-400">
        <ArrowDownLeft size={11} className="mr-1 inline" />
        Вывод — в GRAM (TON): в @CryptoBot или на свой кошелёк.
      </p>
    </div>
  );
}
