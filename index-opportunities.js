const indexSelect = document.getElementById('scan-index');
const indexStatus = document.getElementById('index-scan-status');
const indexCards = document.getElementById('index-scan-cards');
let indexScan;

function renderDailyTrend(row, card) {
  const trend = row.daily_trend;
  const averages = trend && Object.entries(trend.sma);
  if (!averages || !averages.length) {
    node('p', 'Daily moving averages unavailable.', card).className = 'small';
    return;
  }
  const values = averages.map(([days, value]) => days + '-day ' + sharePrice.format(value));
  node('p', 'Daily SMA · ' + values.join(' · '), card);
  const pairs = Object.entries(trend.pairs).map(([pair, state]) => {
    if (state.crossover === 'bullish' && pair === '50/200') return pair + ' golden cross';
    if (state.crossover) return pair + ' ' + state.crossover + ' cross';
    return pair + ' ' + state.position;
  });
  node('p', [...pairs, 'Through ' + trend.as_of + ' · ' + trend.feed].join(' · '), card).className = 'small';
}

function renderEarlyBreakouts(index) {
  node('h3', 'Early Breakouts', indexCards);
  const early = index.early;
  if (!early) {
    node('p', 'Waiting for the first early-breakout scan.', indexCards);
    return;
  }
  const coverage = node('p', early.compared + ' of ' + early.screened
    + ' shortlisted stocks had comparable 5-minute IEX bars.', indexCards);
  coverage.className = 'small';
  if (!early.signals.length) {
    node('p', 'No early breakout signals in this scan.', indexCards);
    return;
  }
  for (const signal of early.signals) {
    const card = node('article', '', indexCards);
    card.className = 'card';
    node('h4', signal.ticker + ' · ' + signal.status, card);
    node('p', sharePrice.format(signal.price) + ' at the last completed bar · '
      + (signal.gain_pct >= 0 ? '+' : '') + signal.gain_pct.toFixed(2) + '% from prior close', card);
    node('p', signal.relative_volume.toFixed(2) + '× normal IEX volume for this 15-minute window · '
      + shareCount.format(signal.shares) + ' shares vs. ' + shareCount.format(signal.usual_shares) + ' usual', card);
    node('p', 'Breakout level ' + sharePrice.format(signal.trigger)
      + ' · A close back below this level invalidates the breakout.', card);
    const flagged = signal.first_buy_at ? ' · First buy alert '
      + easternTime.format(new Date(signal.first_buy_at)) : '';
    node('p', 'First flagged ' + easternTime.format(new Date(signal.first_flagged_at)) + flagged, card);
    if (signal.detected_at && signal.observed_at) {
      const timing = 'Signal bar closed ' + easternTime.format(new Date(signal.observed_at))
        + ' · Scan started ' + easternTime.format(new Date(signal.detected_at));
      node('p', timing + (signal.caught_up ? ' · Earlier bar found on this scan' : ''), card);
    }
    renderDailyTrend(signal, card);
    if (!signal.filing) continue;
    const filing = new URL(signal.filing.url);
    if (filing.protocol === 'https:' && ['www.sec.gov', 'sec.gov'].includes(filing.hostname)) {
      const link = node('a', signal.filing.form + ' filed ' + signal.filing.date, card);
      link.href = filing.href;
      link.style.color = '#acf5e0';
    }
  }
}

function renderIndexScan() {
  const index = indexScan.indexes.find(entry => entry.name === indexSelect.value);
  if (!index) return;
  indexStatus.textContent = 'Last scan ' + easternTime.format(new Date(indexScan.generated_at))
    + ' · ' + shareCount.format(index.covered) + ' of ' + shareCount.format(index.symbols)
    + ' ' + index.source + ' equities had fresh IEX data · ' + index.qualified + ' movers';
  indexCards.replaceChildren();
  renderEarlyBreakouts(index);
  node('h3', 'Biggest Movers', indexCards);
  if (!index.movers.length) {
    node('p', 'No stocks met the +2% gain and $100,000 IEX volume filters.', indexCards);
    return;
  }
  for (const mover of index.movers) {
    const card = node('article', '', indexCards);
    card.className = 'card';
    node('h3', mover.ticker + ' · +' + mover.gain_pct.toFixed(2) + '%', card);
    node('p', sharePrice.format(mover.price) + ' · ' + shareCount.format(mover.iex_shares)
      + ' IEX shares · ' + sharePrice.format(mover.iex_dollar_volume) + ' estimated IEX dollar volume', card);
    renderDailyTrend(mover, card);
    if (!mover.filing) {
      node('p', 'No recent filing matched in the SEC scan.', card);
      continue;
    }
    const filing = mover.filing;
    const url = new URL(filing.url);
    if (url.protocol === 'https:' && ['www.sec.gov', 'sec.gov'].includes(url.hostname)) {
      const link = node('a', filing.form + ' filed ' + filing.date, card);
      link.href = url.href;
      link.style.color = '#acf5e0';
    }
    if (filing.signals.length) node('p', 'Filing signals: ' + filing.signals.join(', '), card);
  }
}

async function refreshIndexScan() {
  try {
    const response = await fetch(
      'https://raw.githubusercontent.com/Sep5242/catalyst-1st/main/data/index-opportunities.json',
      {cache: 'no-store'}
    );
    if (!response.ok) throw new Error('Snapshot unavailable');
    indexScan = await response.json();
    const previous = indexSelect.value;
    indexSelect.replaceChildren();
    for (const index of indexScan.indexes) {
      const option = node('option', index.name, indexSelect);
      option.value = index.name;
    }
    indexSelect.value = indexScan.indexes.some(entry => entry.name === previous) ? previous : 'Russell 2000';
    renderIndexScan();
  } catch {
    indexStatus.textContent = indexCards.childElementCount
      ? 'Refresh unavailable. Showing the last loaded scan.' : 'Index scan unavailable. Retrying shortly.';
  }
}

indexSelect.addEventListener('change', renderIndexScan);
refreshIndexScan();
setInterval(refreshIndexScan, 120000);
