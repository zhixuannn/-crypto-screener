/* 我的分析：記下自己對台股／美股的看法，網站抓後來的股價對答案 */
'use strict';

NAV.splice(NAV.findIndex(([k]) => k === 'perf') + 1, 0, ['ideas', '我的分析']);
ICONS.ideas = '<path d="M9 18h6"/><path d="M10 21h4"/><path d="M12 3a6 6 0 0 0-3.5 10.9c.6.4 1 1.1 1 1.9V16h5v-.2c0-.8.4-1.5 1-1.9A6 6 0 0 0 12 3z"/>';

const IDEA_VIEWS = [['up', '看漲'], ['down', '看跌'], ['flat', '盤整']];
const ideaViewName = (v) => (IDEA_VIEWS.find(([k]) => k === v) || [, '—'])[1];
const ideaViewCls = (v) => v === 'up' ? 'gain' : v === 'down' ? 'loss' : 'amber';
state.ideas = null; state.ideasLoading = false;
state.idf = { market: lsGet('idea_mkt', 'all'), tag: '' };
state.ideaDraft = { code: '', info: null, view: 'up', price: '', reason: '', tags: [], shots: [], busy: false, looking: false };

async function loadIdeas(force) {
  if (state.ideasLoading || (state.ideas && !force)) return;
  state.ideasLoading = true;
  try { state.ideas = await api('GET', '/ideas'); }
  catch (e) { toast('分析紀錄載入失敗：' + e.message); state.ideas = state.ideas || { ideas: [], days: [5, 20], tags: [], flat_pct: 2, max_shots: 3 }; }
  state.ideasLoading = false;
  if (state.route.page === 'ideas') render();
}

// 截圖先縮小再上傳（長邊最多 1600px、JPEG），省空間
async function shrinkImage(file) {
  try {
    const bmp = await createImageBitmap(file);
    const k = Math.min(1, 1600 / Math.max(bmp.width, bmp.height));
    const c = document.createElement('canvas'); c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
    c.getContext('2d').drawImage(bmp, 0, 0, c.width, c.height);
    const blob = await new Promise((res) => c.toBlob(res, 'image/jpeg', 0.82));
    return blob ? new File([blob], 'idea.jpg', { type: 'image/jpeg' }) : file;
  } catch (e) { return file; }
}

const pctTxt = (n) => !fin(n) ? '—' : (n > 0 ? '+' : n < 0 ? '-' : '') + Math.abs(n).toFixed(2) + '%';

function ideaResult(r) {
  if (!r) return h('span', { class: 'muted' }, '—');
  if (r.left != null) return h('span', { class: 'idea-pill wait' }, `還差 ${r.left} 天`);
  return h('span', { class: 'idea-pill ' + (r.ok ? 'ok' : 'no'), title: `${r.date} 收盤 ${fmt(r.close, 4)}${r.manual ? '（你自己改的）' : ''}` },
    (r.ok ? '✓ 對 ' : '✗ 錯 ') + pctTxt(r.chg) + (r.manual ? ' ✎' : ''));
}

function ideaStats(list, days) {
  const one = (arr, n) => { const done = arr.map((x) => x.r[String(n)]).filter((r) => r && r.left == null); const ok = done.filter((r) => r.ok).length; return { n: done.length, ok, rate: done.length ? ok / done.length * 100 : null }; };
  return {
    all: days.map((n) => one(list, n)),
    byView: IDEA_VIEWS.map(([v, name]) => { const arr = list.filter((x) => x.view === v); return { v, name, cnt: arr.length, d: days.map((n) => one(arr, n)) }; }),
  };
}

PAGES.ideas = (page) => {
  if (!state.ideas) loadIdeas();
  const D = state.ideaDraft;
  const data = state.ideas || { ideas: [], days: [5, 20], tags: [], flat_pct: 2, max_shots: 3 };
  const days = data.days || [5, 20];

  page.append(h('div', { class: 'ph' },
    h('div', {}, h('div', { class: 'eyebrow' }, 'My Analysis'), h('h1', {}, '我的分析'),
      h('div', { class: 'sub' }, `記下你對台股／美股的看法，網站幫你看 ${days.join('、')} 個交易日後有沒有照你說的走`)),
    h('div', { class: 'actions' }, h('button', { class: 'btn sm', type: 'button', onclick: () => loadIdeas(true) }, icon('sync', 16), '重新整理'))));

  // ---------------- 新增一筆
  const codeIn = h('input', { type: 'text', value: D.code, placeholder: '台股打數字 2330／美股打 NVDA', autocomplete: 'off', 'aria-label': '股票代號',
    oninput: (e) => { D.code = e.target.value; D.info = null; }, onkeydown: (e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); look(); } }, onblur: () => { if (D.code && !D.info) look(); } });
  const priceIn = h('input', { type: 'number', step: 'any', inputmode: 'decimal', value: D.price, placeholder: '現在價格', 'aria-label': '記錄時的價格', oninput: (e) => { D.price = e.target.value; } });
  const reasonIn = h('textarea', { placeholder: '理由：例如 站上月線、KD 黃金交叉、量能放大…', 'aria-label': '理由', oninput: (e) => { D.reason = e.target.value; } });
  reasonIn.value = D.reason;
  const fileIn = h('input', { type: 'file', accept: 'image/*', multiple: true, hidden: true, onchange: (e) => addShots([...e.target.files]) });

  async function look() {
    const code = (D.code || '').trim(); if (!code || D.looking) return;
    D.looking = true; render();
    try { D.info = await api('GET', '/ideas/lookup?code=' + encodeURIComponent(code)); if (!D.price && fin(D.info.price)) D.price = String(+D.info.price.toFixed(4)); }
    catch (e) { D.info = null; toast(e.message); }
    D.looking = false; render();
  }
  async function addShots(files) {
    const max = data.max_shots || 3;
    files = files.filter((f) => /^image\//.test(f.type)).slice(0, Math.max(0, max - D.shots.length));
    if (!files.length) { toast(`截圖最多 ${max} 張`); return; }
    D.busy = true; render();
    try { const small = await Promise.all(files.map(shrinkImage)); D.shots.push(...await uploadFiles(small)); } catch (e) { toast('上傳失敗：' + e.message); }
    D.busy = false; render();
  }
  async function save(btn) {
    if (!D.code.trim()) { toast('先填股票代號'); return; }
    btn.disabled = true;
    try {
      await api('POST', '/ideas', { code: D.code, view: D.view, price: D.price, reason: D.reason, tags: D.tags, shots: D.shots });
      state.ideaDraft = { code: '', info: null, view: 'up', price: '', reason: '', tags: [], shots: [], busy: false, looking: false };
      toast('記下來了'); await loadIdeas(true);
    } catch (e) { toast(e.message); btn.disabled = false; }
  }

  const info = D.looking ? h('span', { class: 'muted' }, '查詢中…')
    : D.info ? h('span', {}, h('b', {}, `${D.info.code} ${D.info.name || ''}`), h('span', { class: 'muted' }, `（${D.info.market === 'tw' ? '台股' : '美股'}・目前 ${fmt(D.info.price, 4)}）`))
      : h('span', { class: 'muted' }, '打完代號按 Enter，會自動帶出名稱和目前價格');

  page.append(h('div', { class: 'card idea-form' },
    h('div', { class: 'card-h' }, h('div', {}, h('h2', {}, '新增一筆分析'), h('div', { class: 'desc' }, '股票、看法、價格記下去就不能改（理由、截圖、標籤之後可以補）'))),
    h('div', { class: 'idea-row' }, h('label', { class: 'f' }, '股票代號', codeIn), h('div', { class: 'idea-info' }, info)),
    h('div', { class: 'idea-row' },
      h('div', { class: 'f' }, h('span', {}, '我的看法'), h('div', { class: 'seg boxed idea-view' }, IDEA_VIEWS.map(([k, l]) => h('button', { type: 'button', 'aria-pressed': String(D.view === k), class: ideaViewCls(k), onclick: () => { D.view = k; render(); } }, l)))),
      h('label', { class: 'f' }, '記錄時的價格', priceIn)),
    h('div', { class: 'f' }, h('span', {}, '用了哪些方法（選填，之後可以看哪個方法最準）'),
      h('div', { class: 'tagbox' }, (data.tags || []).map((t) => h('button', { type: 'button', class: 'tag', 'aria-pressed': String(D.tags.includes(t)), onclick: () => { D.tags = D.tags.includes(t) ? D.tags.filter((x) => x !== t) : [...D.tags, t]; render(); } }, t)))),
    h('label', { class: 'f' }, '理由', reasonIn),
    h('div', { class: 'idea-shots' },
      D.shots.map((p) => h('div', { class: 'sheet-thumb' }, h('img', { src: `/journal/shot/${p}`, alt: '截圖', onclick: () => viewImg(`/journal/shot/${p}`) }), h('button', { type: 'button', 'aria-label': '移除', onclick: () => { D.shots = D.shots.filter((x) => x !== p); render(); } }, '×'))),
      D.busy ? h('div', { class: 'sheet-thumb busy' }, '上傳中…') : null,
      D.shots.length < (data.max_shots || 3) ? h('button', { class: 'btn sm', type: 'button', onclick: () => fileIn.click() }, icon('image', 16), `加截圖（最多 ${data.max_shots || 3} 張）`) : null, fileIn,
      h('span', { style: 'flex:1' }),
      h('button', { class: 'btn primary', type: 'button', disabled: D.busy || null, onclick: (e) => save(e.currentTarget) }, '記下來'))));

  if (!state.ideas) { page.append(h('div', { class: 'card' }, h('div', { class: 'empty' }, '載入中…'))); return; }

  // ---------------- 篩選＋準確率
  const F = state.idf;
  let list = data.ideas || [];
  if (F.market !== 'all') list = list.filter((x) => x.market === F.market);
  if (F.tag) list = list.filter((x) => (x.tags || []).includes(F.tag));
  const st = ideaStats(list, days);
  const rateCls = (r) => r == null ? '' : r >= 50 ? 'gain' : 'loss';

  page.append(h('div', { class: 'card' },
    h('div', { class: 'card-h' }, h('div', {}, h('h2', {}, '準確率'), h('div', { class: 'desc' }, `看漲：之後漲了算對；看跌：之後跌了算對；盤整：漲跌在 ±${data.flat_pct}% 以內算對`)),
      h('div', { class: 'chips' },
        h('div', { class: 'seg boxed' }, [['all', '全部'], ['tw', '台股'], ['us', '美股']].map(([k, l]) => h('button', { type: 'button', 'aria-pressed': String(F.market === k), onclick: () => { F.market = k; lsSet('idea_mkt', k); render(); } }, l))),
        h('select', { 'aria-label': '只看某個方法', onchange: (e) => { F.tag = e.target.value; render(); } },
          h('option', { value: '' }, '全部方法'), (data.tags || []).map((t) => h('option', { value: t, selected: F.tag === t || null }, `只看用了「${t}」`))))),
    h('div', { class: 'grid4 idea-kpis' },
      st.all.map((x, i) => h('div', { class: 'idea-kpi' }, h('small', {}, `${days[i]} 天後`), h('b', { class: rateCls(x.rate) }, x.rate == null ? '—' : fmtPct(x.rate, 0)), h('small', {}, `${x.ok} 對／${x.n} 筆有結果`))),
      st.byView.filter((v) => v.cnt).slice(0, 4 - st.all.length).map((v) => h('div', { class: 'idea-kpi' }, h('small', {}, `${v.name}（${v.cnt} 筆）`),
        h('b', { class: rateCls(v.d[0].rate) }, v.d[0].rate == null ? '—' : fmtPct(v.d[0].rate, 0)), h('small', {}, v.d.map((d, i) => `${days[i]}天 ${d.rate == null ? '—' : fmtPct(d.rate, 0)}`).join('・'))))),
    st.byView.filter((v) => v.cnt).length > 2 ? h('div', { class: 'desc', style: 'margin-top:10px' }, st.byView.filter((v) => v.cnt).map((v) => `${v.name} ${v.cnt} 筆：` + v.d.map((d, i) => `${days[i]}天 ${d.rate == null ? '—' : fmtPct(d.rate, 0)}`).join('、')).join('　')) : null));

  // ---------------- 紀錄列表
  page.append(h('div', { class: 'card' },
    h('div', { class: 'card-h' }, h('div', {}, h('h2', {}, '我的分析紀錄'), h('div', { class: 'desc' }, '點一筆看理由、截圖，也可以自己改成對／錯'))),
    !list.length ? h('div', { class: 'empty' }, h('strong', {}, '還沒有紀錄'), '在上面記下你的第一筆分析') :
      h('div', { class: 'tbl-wrap' }, h('table', { class: 't idea-t' },
        h('thead', {}, h('tr', {}, h('th', { class: 'hide-sm' }, '日期'), h('th', {}, '股票'), h('th', {}, '看法'), h('th', { class: 'n hide-sm' }, '記錄價'), h('th', { class: 'n hide-sm' }, '到今天'), days.map((n) => h('th', { class: 'hide-sm' }, `${n} 天後`)), h('th', { class: 'show-sm' }, '結果'))),
        h('tbody', {}, list.map((x) => h('tr', { class: 'click', onclick: () => openIdea(x.id) },
          h('td', { class: 'hide-sm' }, x.date ? x.date.slice(5).replace('-', '/') : '—', h('small', {}, x.market === 'tw' ? '台股' : '美股')),
          h('td', {}, h('b', {}, x.code), h('small', {}, x.name || '')),
          h('td', { class: ideaViewCls(x.view) }, h('b', {}, ideaViewName(x.view)), h('small', { class: 'sm-only' }, x.date ? x.date.slice(5).replace('-', '/') : ''), (x.shots || []).length ? h('small', {}, `📷 ${x.shots.length}`) : null),
          h('td', { class: 'n hide-sm' }, fmt(x.price, 4)),
          h('td', { class: 'n hide-sm ' + cls(x.now && x.now.chg) }, x.now ? pctTxt(x.now.chg) : '—'),
          days.map((n) => h('td', { class: 'hide-sm' }, ideaResult((x.r || {})[String(n)]))),
          h('td', { class: 'show-sm' }, days.map((n) => h('div', { class: 'idea-sm' }, h('small', {}, `${n}天`), ideaResult((x.r || {})[String(n)])))))))))));
};

function openIdea(id) {
  const x = ((state.ideas || {}).ideas || []).find((i) => i.id === id); if (!x) return;
  const data = state.ideas; const days = data.days || [5, 20];
  const S = { reason: x.reason || '', tags: [...(x.tags || [])], shots: [...(x.shots || [])], busy: false };
  const close = () => wrapEl.remove();
  const fileIn = h('input', { type: 'file', accept: 'image/*', multiple: true, hidden: true, onchange: async (e) => {
    const files = [...e.target.files].filter((f) => /^image\//.test(f.type)).slice(0, Math.max(0, (data.max_shots || 3) - S.shots.length));
    if (!files.length) { toast(`截圖最多 ${data.max_shots || 3} 張`); return; }
    S.busy = true; draw();
    try { S.shots.push(...await uploadFiles(await Promise.all(files.map(shrinkImage)))); } catch (err) { toast('上傳失敗：' + err.message); }
    S.busy = false; draw();
  } });
  const patch = async (body, msg) => { try { await api('PATCH', `/ideas/${x.id}`, body); toast(msg); await loadIdeas(true); close(); } catch (e) { toast(e.message); } };
  const body = h('div', { class: 'sheet-b' });
  function draw() {
    const reasonIn = h('textarea', { 'aria-label': '理由', oninput: (e) => { S.reason = e.target.value; } }); reasonIn.value = S.reason;
    body.replaceChildren(
      h('div', { class: 'sheet-info' }, h('b', {}, `${x.code} ${x.name || ''}`), ` · ${x.market === 'tw' ? '台股' : '美股'} · `,
        h('b', { class: ideaViewCls(x.view) }, ideaViewName(x.view)), ` · 記錄價 ${fmt(x.price, 4)} · ${fmtDTY(x.created_at)}`,
        x.now ? h('span', {}, ' · 到今天 ', h('b', { class: cls(x.now.chg) }, pctTxt(x.now.chg))) : null),
      h('div', { class: 'idea-judge' }, days.map((n) => {
        const r = (x.r || {})[String(n)] || {};
        const ov = x[`override${n}`];
        return h('div', { class: 'idea-kpi' }, h('small', {}, `${n} 個交易日後`), ideaResult(r),
          r.left == null && r.date ? h('small', {}, `${r.date} 收盤 ${fmt(r.close, 4)}`) : null,
          r.left == null && r.date ? h('div', { class: 'seg boxed' },
            [[null, '照網站判斷'], [true, '算對'], [false, '算錯']].map(([v, l]) => h('button', { type: 'button', 'aria-pressed': String((ov ?? null) === v), onclick: () => patch({ [`override${n}`]: v }, '已更新') }, l))) : null);
      })),
      h('div', { class: 'sheet-lbl' }, '用了哪些方法'),
      h('div', { class: 'tagbox' }, (data.tags || []).map((t) => h('button', { type: 'button', class: 'tag', 'aria-pressed': String(S.tags.includes(t)), onclick: () => { S.tags = S.tags.includes(t) ? S.tags.filter((y) => y !== t) : [...S.tags, t]; draw(); } }, t))),
      h('div', { class: 'sheet-lbl' }, '理由（可以補充）'), reasonIn,
      h('div', { class: 'idea-shots' },
        S.shots.map((p) => h('div', { class: 'sheet-thumb' }, h('img', { src: `/journal/shot/${p}`, alt: '截圖', onclick: () => viewImg(`/journal/shot/${p}`) }), h('button', { type: 'button', 'aria-label': '移除', onclick: () => { S.shots = S.shots.filter((y) => y !== p); draw(); } }, '×'))),
        S.busy ? h('div', { class: 'sheet-thumb busy' }, '上傳中…') : null,
        S.shots.length < (data.max_shots || 3) ? h('button', { class: 'btn sm', type: 'button', onclick: () => fileIn.click() }, icon('image', 16), '加截圖') : null, fileIn));
  }
  draw();
  const sheet = h('div', { class: 'sheet', role: 'dialog', 'aria-modal': 'true', 'aria-label': '分析內容' },
    h('div', { class: 'sheet-grip' }),
    h('div', { class: 'sheet-h' }, h('div', {}, h('h2', {}, `${x.code} ${x.name || ''}`), h('div', { class: 'sub' }, `${x.date} 的分析`)),
      h('button', { class: 'iconbtn', type: 'button', 'aria-label': '關閉', onclick: close }, icon('x'))),
    body,
    h('div', { class: 'sheet-f', style: 'display:flex;gap:10px;align-items:center' },
      h('button', { class: 'btn danger', type: 'button', onclick: (e) => confirmClick(e.currentTarget, '再按一次刪除', async () => { try { await api('DELETE', `/ideas/${x.id}`); toast('已刪除'); await loadIdeas(true); close(); } catch (err) { toast(err.message); } }) }, icon('trash', 16), '刪除'),
      h('span', { style: 'flex:1' }),
      h('button', { class: 'btn primary', type: 'button', onclick: () => patch({ reason: S.reason, tags: S.tags, shots: S.shots }, '已儲存') }, '儲存')));
  const wrapEl = h('div', { class: 'sheet-wrap' }, h('div', { class: 'scrim', onclick: close }), sheet);
  document.body.append(wrapEl);
}
