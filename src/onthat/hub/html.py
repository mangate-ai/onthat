"""HTML for the hub's pages: every value escaped, no scripts.

Pages are put together from `Safe` fragments. Anything that is not `Safe` (a headline, a
name, a search query) is escaped as it is joined in, so text people shared can never turn
into markup. Pages need no JavaScript and load nothing from anywhere else: the style, the
icons (an inline SVG sprite, used by same-document reference) and the fonts (the system's)
are all in the page.
"""

from __future__ import annotations

import base64
import hashlib
import html
import zlib
from collections.abc import Iterable
from datetime import date

from onthat.shared import recency as recency  # the pages' recency words, one definition


def left_ago(left_on: str, today: date) -> str:
    """When a kept pack's item left the board: in days for the first week, as
    `recency` says them, then in weeks."""
    days = (today - date.fromisoformat(left_on)).days
    if days < 7:
        return f"left the board {recency(left_on, today)}"
    weeks = days // 7
    return f"left the board {weeks} week{'' if weeks == 1 else 's'} ago"


class Safe(str):
    """Markup written in this package's templates, or built only from escaped values."""


def esc(value: object) -> Safe:
    """`value` as HTML text. `Safe` passes through unchanged."""
    if isinstance(value, Safe):
        return value
    return Safe(html.escape(str(value), quote=True))


def tag(template: str, *values: object) -> Safe:
    """Fill the `{}` holes of trusted markup, escaping every value."""
    return Safe(template.format(*(esc(v) for v in values)))


def concat(parts: Iterable[object], sep: str = "") -> Safe:
    """Parts joined by `sep`, each escaped unless already `Safe`."""
    return Safe(esc(sep).join(esc(p) for p in parts))


def hue(key: int | str) -> str:
    """One of six colour classes, c1–c6, from a stable hash: a member id picks by itself, so
    the first six members all differ; a project name through CRC-32. Never random, so a
    person or a project has the same colour on every page and after every restart."""
    n = key if isinstance(key, int) else zlib.crc32(key.encode())
    return f"c{n % 6 + 1}"


def avatar(member_id: int, name: str, size: str = "") -> Safe:
    """A member's initial in their colour. Decorative: their name is always beside it."""
    classes = " ".join(c for c in ("av", hue(member_id), size) if c)
    return tag('<span class="{}" aria-hidden="true">{}</span>', classes, name[:1].upper())


def icon(name: str) -> Safe:
    """One of the sprite's icons (`_ICONS`), drawn in the text colour."""
    return tag('<svg class="i" aria-hidden="true"><use href="#i-{}"/></svg>', name)


STYLE = Safe(
    """:root{color-scheme:light dark;
--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,system-ui,sans-serif;
--round:ui-rounded,"SF Pro Rounded",var(--sans);
--mono:ui-monospace,"SF Mono",Menlo,Consolas,"Liberation Mono",monospace;
--bg:#f6f5f2;--sf:#fff;--sf2:#efede8;--ink:#1c1b19;--mut:#5c5751;--line:#e3dfd8;--ln2:#8a847c;
--acc:#4338ca;--acc-ink:#fff;--acc-sf:#eef0fe;--acc-tx:#3730a3;--focus:#2563eb;
--ok-sf:#dcfce7;--ok-tx:#166534;--ok-dot:#16a34a;--bad:#b91c1c;--bad-sf:#fef2f2;
--warn-sf:#fffbeb;--warn-ln:#f3d27c;--warn-tx:#7a3e05;
--shadow:0 1px 2px rgba(28,27,25,.05),0 6px 24px rgba(28,27,25,.07);
--a1b:#e0e7ff;--a1f:#3730a3;--a2b:#ffe4e6;--a2f:#9f1239;--a3b:#ccfbf1;--a3f:#115e59;
--a4b:#fef3c7;--a4f:#92400e;--a5b:#ede9fe;--a5f:#5b21b6;--a6b:#e0f2fe;--a6f:#075985}
@media (prefers-color-scheme:dark){:root{
--bg:#111113;--sf:#1a1a1e;--sf2:#24242a;--ink:#ededf0;--mut:#a6a6b0;--line:#30303a;--ln2:#6e6e7a;
--acc:#a5b4fc;--acc-ink:#17153a;--acc-sf:#262a52;--acc-tx:#c7d2fe;--focus:#93c5fd;
--ok-sf:#0f2e1c;--ok-tx:#86efac;--ok-dot:#4ade80;--bad:#fca5a5;--bad-sf:#2c1416;
--warn-sf:#2a2007;--warn-ln:#6b5014;--warn-tx:#fcd34d;
--shadow:0 1px 2px rgba(0,0,0,.4),0 8px 28px rgba(0,0,0,.28);
--a1b:#312e81;--a1f:#e0e7ff;--a2b:#4c0519;--a2f:#fecdd3;--a3b:#134e4a;--a3f:#ccfbf1;
--a4b:#451a03;--a4f:#fde68a;--a5b:#2e1065;--a5f:#ddd6fe;--a6b:#082f49;--a6f:#bae6fd}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--sans);
overflow-wrap:anywhere;-webkit-text-size-adjust:100%}
a{color:var(--acc-tx);text-underline-offset:2px}
:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
h1,h2{text-wrap:balance}
[hidden]{display:none!important}
.vh{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.sprite{position:absolute}
.i{width:16px;height:16px;flex:none;fill:none;stroke:currentColor;stroke-width:1.8;
stroke-linecap:round;stroke-linejoin:round}
code{font:13px/1.4 var(--mono);background:var(--sf2);padding:2px 6px;border-radius:6px}
.err{color:var(--bad);font-weight:600}
.quiet,.hint{color:var(--mut);font-size:13.5px}
/* top bar */
.bar{display:flex;flex-wrap:wrap;align-items:center;gap:6px 18px;padding:10px 20px;
background:var(--sf);border-bottom:1px solid var(--line)}
.brand{display:inline-flex;align-items:center;gap:8px;font:700 17px/1 var(--round);
color:var(--ink);text-decoration:none}
.logo{width:24px;height:24px}.logo rect{fill:var(--acc)}
.logo path{fill:none;stroke:var(--acc-ink);stroke-width:2.4;stroke-linecap:round}
.bar nav{display:flex;flex-wrap:wrap;align-items:center;gap:2px;margin-left:auto}
.bar nav a{display:inline-flex;align-items:center;gap:6px;padding:7px 11px;border-radius:999px;
color:var(--mut);text-decoration:none;font:500 14px/1 var(--sans)}
.bar nav a:hover{background:var(--sf2);color:var(--ink)}
.bar nav a[aria-current]{background:var(--acc-sf);color:var(--acc-tx);font-weight:600}
.bar nav a.me{padding:3px 10px 3px 3px}
.signed{margin-left:auto;font-size:13px;color:var(--mut)}
main{max-width:880px;margin:0 auto;padding:24px 20px 56px}
/* people and projects: c1..c6 come from hue() */
.c1{--ab:var(--a1b);--af:var(--a1f)}.c2{--ab:var(--a2b);--af:var(--a2f)}
.c3{--ab:var(--a3b);--af:var(--a3f)}.c4{--ab:var(--a4b);--af:var(--a4f)}
.c5{--ab:var(--a5b);--af:var(--a5f)}.c6{--ab:var(--a6b);--af:var(--a6f)}
.av{display:inline-grid;place-items:center;width:22px;height:22px;border-radius:50%;
background:var(--ab);color:var(--af);font:700 11px/1 var(--sans);flex:none}
.av.lg{width:60px;height:60px;font:700 24px/1 var(--round)}
.dot{display:inline-block;width:10px;height:10px;border-radius:3px;background:var(--af);flex:none}
.who{display:inline-flex;align-items:center;gap:6px;padding:2px 9px 2px 2px;border-radius:999px;
background:var(--sf2);color:var(--ink);font-weight:600;text-decoration:none}
.who:hover{background:var(--acc-sf);color:var(--acc-tx)}
.pj{display:inline-flex;align-items:center;gap:7px;color:var(--ink);font-weight:600;
text-decoration:none}
.pj:hover{color:var(--acc-tx);text-decoration:underline}
.ro{font:600 11px/1 var(--sans);text-transform:uppercase;letter-spacing:.06em;color:var(--mut);
border:1px solid var(--line);border-radius:999px;padding:3px 7px}
/* buttons and chips */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;
border:1px solid var(--ln2);background:var(--sf);color:var(--ink);font:600 14px/1 var(--sans);
padding:11px 16px;border-radius:999px;cursor:pointer;text-decoration:none;white-space:nowrap}
.btn:hover{background:var(--sf2)}
.btn.pri{background:var(--acc);border-color:var(--acc);color:var(--acc-ink)}
.btn.pri:hover{filter:brightness(1.1)}
.btn.danger{color:var(--bad);border-color:var(--bad);background:transparent}
.btn.danger:hover{background:var(--bad-sf)}
.btn.sm{padding:7px 12px;font-size:13px}
.btn.lg{padding:18px 52px;font-size:20px;font-weight:700}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 6px;padding:0;list-style:none}
.chip{display:inline-flex;align-items:center;gap:7px;padding:7px 13px;border-radius:999px;
background:var(--sf);border:1px solid var(--line);color:var(--ink);text-decoration:none;
font:500 13.5px/1.3 var(--sans);cursor:pointer;text-align:left}
.chip:hover{border-color:var(--acc);color:var(--acc-tx)}
.chip .i{color:var(--acc-tx)}
.chip[aria-current]{background:var(--acc);border-color:var(--acc);color:var(--acc-ink)}
/* the search and ask box */
.ask{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:8px 8px 8px 16px;
background:var(--sf);border:1px solid var(--ln2);border-radius:22px;box-shadow:var(--shadow)}
.ask:has(input:focus-visible,textarea:focus-visible){outline:2px solid var(--focus);
outline-offset:2px}
.ask>.i{color:var(--mut)}
.ask input,.ask textarea{flex:1 1 160px;min-width:0;border:0;background:transparent;
color:var(--ink);font:16px/1.4 var(--sans);padding:9px 0;-webkit-appearance:none;appearance:none}
@supports selector(:has(a)){.ask input:focus-visible,.ask textarea:focus-visible{outline:none}}
.ask textarea{flex-basis:100%;resize:vertical;min-height:3.2em}
.ask ::placeholder{color:var(--mut);opacity:1}
.go{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin-left:auto}
.go select{font:500 14px/1.2 var(--sans);color:var(--ink);background:var(--sf2);
border:1px solid var(--line);border-radius:999px;padding:9px 12px;max-width:100%;cursor:pointer}
.chips.stage{margin:22px 0 14px}
.suggest{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0 0}
.suggest .k{width:100%;font-size:12.5px;color:var(--mut);margin:0}
.ask+.hint{margin:10px 0 0}
/* headings */
.kicker{margin:0;font:650 12.5px/1.3 var(--sans);letter-spacing:.08em;text-transform:uppercase;
color:var(--acc-tx)}
.ptitle{font:700 clamp(26px,5.6vw,32px)/1.15 var(--round);letter-spacing:-.015em;margin:6px 0}
.lede{color:var(--mut);margin:0 0 20px;max-width:62ch}
.ptitle+.ask,.ptitle+.empty{margin-top:18px}
.sh{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;
gap:6px 12px;margin:34px 0 12px}
.sh h2{margin:0;font:700 12.5px/1.2 var(--sans);letter-spacing:.09em;text-transform:uppercase;
color:var(--mut)}
.sh p{margin:0;font-size:13.5px;color:var(--mut)}
/* project cards and items */
.proj{background:var(--sf);border:1px solid var(--line);border-radius:18px;margin:0 0 14px;
overflow:hidden}
.proj>header{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;padding:14px 18px;
border-bottom:1px solid var(--line)}
.proj h3{margin:0;font:650 16.5px/1.3 var(--sans)}
.count{font-size:13px;color:var(--mut)}
.more{margin-left:auto;font-size:13.5px;display:inline-flex;align-items:center;gap:4px}
.more+.more{margin-left:0}
.items{list-style:none;margin:0;padding:0}
.items>li{padding:15px 18px;border-top:1px solid var(--line)}
.items>li:first-child{border-top:0}
.item h4,.card .hl{margin:0;font:600 15.5px/1.4 var(--sans)}
.item p,.card p{margin:3px 0 0;color:var(--mut);font-size:14.5px;max-width:68ch}
.meta{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;margin:9px 0 0;
font-size:13px;color:var(--mut)}
.repo{display:inline-flex;align-items:center;gap:5px;font:12.5px/1.3 var(--mono)}
.when.new::before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;
background:var(--ok-dot);margin-right:6px}
.proj>footer{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;padding:10px 18px;
border-top:1px solid var(--line);font-size:13px;color:var(--mut)}
.proj>footer .who{font-size:13px}
/* Projects rows: a project or a team group as one <details>, opened in place */
.proj>summary{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;padding:13px 18px;
cursor:pointer;list-style:none}
.proj>summary::-webkit-details-marker{display:none}
.proj>summary:hover{background:var(--sf2)}
.proj>summary:focus-visible{outline-offset:-3px}
.proj[open]>summary{border-bottom:1px solid var(--line)}
.proj>summary h3{display:inline-flex;align-items:center;gap:7px}
.proj>summary h3 .i{color:var(--acc-tx)}
.proj>summary>.i{color:var(--mut);transition:transform .15s}
.proj[open]>summary>.i{transform:rotate(90deg)}
.side{display:inline-flex;align-items:center;gap:12px;margin-left:auto;font-size:13px;
color:var(--mut)}
.avs{display:inline-flex}
.avs .av{box-shadow:0 0 0 2px var(--sf)}
.avs .av+.av{margin-left:-5px}
.av.plus{width:auto;min-width:22px;padding:0 5px;border-radius:999px;background:var(--sf2);
color:var(--mut)}
.proj>summary .flag{font-size:13px;padding-top:1px;padding-bottom:1px}
.grp>.sub{padding:12px;background:var(--bg)}
.grp .proj{margin:0 0 10px}
.grp .proj:last-child{margin:0}
@media (prefers-reduced-motion:reduce){.proj>summary>.i{transition:none}}
.pack{margin:8px 0 0;font-size:14px}
.pack>summary{cursor:pointer;color:var(--mut);font-size:13px;font-weight:600}
.pack p{margin:6px 0 0;color:var(--mut);max-width:68ch}
.item p.lesson{margin:10px 0 0;color:var(--ink)}
.flag{display:inline-flex;align-items:center;gap:6px;padding:3px 10px 3px 8px;border-radius:999px;
background:var(--warn-sf);border:1px solid var(--warn-ln);color:var(--warn-tx);font-weight:600}
.soft{display:flex;gap:12px;align-items:flex-start;padding:14px 16px;border-radius:14px;
background:var(--sf2);color:var(--mut);font-size:14px;margin:22px 0 0}
.soft .i{margin-top:2px}
.phead{display:flex;flex-wrap:wrap;align-items:center;gap:16px;margin:6px 0 24px}
.phead .ptitle{margin:0}
.phead p{margin:2px 0 0;color:var(--mut)}
.phead form{margin-left:auto}
/* overlaps and sources */
.pair{background:var(--sf);border:1px solid var(--line);border-radius:18px;padding:16px;
margin:0 0 14px}
.twin{display:grid;grid-template-columns:1fr auto 1fr;gap:12px;align-items:stretch}
.twin.stack{grid-template-columns:1fr}
.col{display:grid;gap:12px;min-width:0}
.card{border:1px solid var(--line);border-radius:14px;padding:14px 16px;background:var(--bg);
min-width:0}
.eq{align-self:center;justify-self:center;display:grid;place-items:center;width:36px;
height:36px;border-radius:50%;background:var(--warn-sf);border:1px solid var(--warn-ln);
color:var(--warn-tx);font:700 18px/1 var(--sans)}
.pair footer{display:flex;align-items:flex-start;gap:8px;margin:14px 0 0;font-size:14px;
color:var(--mut)}
.pair footer .i{margin-top:3px}
.stamp{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:var(--mut);
background:var(--sf2);border-radius:999px;padding:5px 11px;margin:0 0 18px}
/* ask */
.q{font:700 clamp(22px,5vw,28px)/1.2 var(--round);letter-spacing:-.015em;margin:28px 0 14px}
.answer{background:var(--sf);border:1px solid var(--line);border-radius:20px;padding:20px 22px;
box-shadow:var(--shadow)}
.lab{display:flex;align-items:center;gap:8px;font:650 13px/1 var(--sans);color:var(--acc-tx);
margin:0 0 12px}
.txt{font-size:17px;line-height:1.7;margin:0}
.ref{display:inline-grid;place-items:center;min-width:21px;height:21px;padding:0 5px;
margin:0 1px;border-radius:7px;background:var(--acc-sf);color:var(--acc-tx);
font:700 11.5px/1 var(--sans);text-decoration:none;vertical-align:2px}
a.ref:hover{background:var(--acc);color:var(--acc-ink)}
.srcs{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr));gap:12px;
margin:18px 0 0;padding:0;list-style:none}
.srcs .card:target{border-color:var(--acc);outline:2px solid var(--acc)}
.card .top{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 8px;
font-size:13px}
.prov{display:flex;flex-wrap:wrap;gap:6px 18px;margin:18px 0 0;padding:14px 0 0;
border-top:1px dashed var(--line);font-size:13px;color:var(--mut)}
.prov span{display:inline-flex;align-items:center;gap:6px}
.refuse{display:flex;gap:14px;align-items:flex-start;padding:18px 20px;border-radius:18px;
background:var(--sf);border:1px solid var(--line)}
.refuse .ic{display:grid;place-items:center;width:38px;height:38px;border-radius:50%;
background:var(--sf2);color:var(--mut);flex:none}
.refuse p{margin:0}
.refuse .fixed{font-size:16.5px;font-weight:600;margin:2px 0 6px}
/* join */
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,230px),1fr));gap:12px}
.fact{background:var(--sf);border:1px solid var(--line);border-radius:18px;padding:18px 18px 14px}
.fact.no{border-color:var(--bad)}
.fact h2{display:flex;align-items:center;gap:9px;margin:0 0 8px;font:650 15.5px/1.3 var(--sans)}
.fact ul{margin:0;padding:0;list-style:none;color:var(--mut);font-size:14px}
.fact li{display:flex;gap:8px;margin:0 0 5px}.em{flex:none;width:1.4em;text-align:center}
.choices{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr));
gap:12px;margin:22px 0 0}
.choice{display:flex;flex-direction:column;gap:10px;padding:20px;border-radius:20px;
border:1px solid var(--line);background:var(--sf)}
.choice.main{border:2px solid var(--acc);box-shadow:var(--shadow)}
.choice h2{margin:0;font:700 19px/1.2 var(--round);display:flex;align-items:center;gap:9px}
.choice p{margin:0;color:var(--mut);font-size:14px;flex:1}
.choice form{margin:0}.choice .btn{width:100%}
.for{font:650 12px/1 var(--sans);letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.done{background:var(--sf);border:2px solid var(--acc);border-radius:20px;padding:20px;
box-shadow:var(--shadow);margin:0 0 22px}
.done h2{margin:0 0 4px;font:700 20px/1.25 var(--round)}
.done .lede{margin:0;max-width:none}
.panel h3{margin:18px 0 2px;font:650 15px/1.3 var(--sans)}
.done .timer+.lede{margin:14px 0 0}
.done .cmd+.timer{margin-top:-2px}
.done form{margin:12px 0 0}
.done form+.lede{margin:16px 0 0}
.reveal{margin:12px 0 0}.reveal>summary{list-style:none;cursor:pointer;display:inline-flex}
.reveal>summary::-webkit-details-marker{display:none}.reveal[open]>summary{display:none}
.reveal+.lede{margin:16px 0 0}
.done>.lede+.lede{margin:8px 0 0}
.toast{position:fixed;left:50%;bottom:28px;z-index:9;transform:translate(-50%,16px);opacity:0;
background:var(--ink);color:var(--bg);font:600 16px/1 var(--sans);padding:14px 22px;
border-radius:999px;box-shadow:var(--shadow);pointer-events:none;
transition:opacity .2s,transform .2s}
.toast.on{opacity:1;transform:translate(-50%,0)}
@media (prefers-reduced-motion:reduce){.toast{transition:none}}
/* Setup: larger type throughout */
.setup .lede{font-size:18px}.setup .done h2{font-size:24px}.setup .panel h2{font-size:20px}
.setup .panel>p{font-size:17px}.setup .timer{font-size:16px}
.setup .cmd{font-size:15px}.setup code{font-size:15px}.setup .btn:not(.lg,.sm){font-size:16px}
.setup .panel h3{margin:22px 0 4px;font:650 17px/1.3 var(--sans)}
.setup .steps li{font-size:17px}.setup .fold>summary{font-size:17px}
/* under the steps: the update, for a laptop set up already */
.update{margin:20px 0 0;padding:18px 0 0;border-top:1px solid var(--line)}
.update p{margin:0;color:var(--mut)}.update .cmd{margin:12px 0}.setup .update p{font-size:17px}
/* the facts on what is shared, folded below the steps */
.fold{margin:26px 0 0}
.fold>summary{display:inline-flex;align-items:center;gap:8px;cursor:pointer;list-style:none;
color:var(--mut);font:650 15px/1.3 var(--sans);padding:6px 0}
.fold>summary::-webkit-details-marker{display:none}.fold>summary:hover{color:var(--ink)}
.fold[open]>summary{margin:0 0 12px}.fold[open]>summary .i{transform:rotate(90deg)}
.cmd{background:#15151a;color:#e9e9f0;border:1px solid #2c2c35;border-radius:14px;
padding:16px 18px;font:13.5px/1.6 var(--mono);white-space:pre-wrap;margin:14px 0 12px}
.cmd .p{color:#9ba3c9;-webkit-user-select:none;user-select:none}
.cmd .tk{color:#fcd34d}
.cmd{position:relative;padding-right:92px}
.cmd .copy{position:absolute;top:10px;right:10px;font:600 13px/1 var(--sans);color:#e9e9f0;
background:#2a2a33;border:1px solid #3a3a46;border-radius:8px;padding:7px 11px;cursor:pointer;
-webkit-user-select:none;user-select:none}
.cmd .copy:hover{background:#34343f}
.timer{display:flex;flex-wrap:wrap;gap:8px 16px;font-size:13.5px;color:var(--mut)}
.timer span{display:inline-flex;align-items:center;gap:6px}
/* me and admin */
.panel{background:var(--sf);border:1px solid var(--line);border-radius:18px;padding:18px 20px;
margin:0 0 14px}
.panel h2{margin:0 0 4px;font:650 16px/1.3 var(--sans)}
.panel>p{margin:0 0 12px;color:var(--mut);font-size:14px}
.panel.danger{border-color:var(--bad)}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:0}
label.f{display:block;font-size:13px;font-weight:600;margin:0 0 6px}
input[type=text]{font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--ln2);
border-radius:12px;padding:10px 12px;flex:1 1 180px;min-width:0}
.check{display:inline-flex;gap:8px;align-items:flex-start;font-size:14px}
.check input{width:18px;height:18px;margin:1px 0 0;accent-color:var(--bad);flex:none}
.dev{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;padding:12px 0;
border-top:1px solid var(--line)}
.dev .nm{display:inline-flex;align-items:center;gap:8px;font-weight:600}
.dev .meta{flex:1 1 200px;margin:0}
.dev form{margin:0}
table.mem{width:100%;border-collapse:collapse;font-size:14px}
.mem th{text-align:left;font:650 11.5px/1 var(--sans);text-transform:uppercase;
letter-spacing:.08em;color:var(--mut);padding:10px;border-bottom:1px solid var(--line)}
.mem td{padding:12px 10px;border-bottom:1px solid var(--line);vertical-align:middle}
.mem tr:last-child td{border-bottom:0}
.mem td form{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;
justify-content:flex-end;margin:0}
.mem .em{color:var(--mut)}
/* the empty board */
.empty{text-align:center;padding:40px 22px 30px;background:var(--sf);
border:1px solid var(--line);border-radius:22px}
.empty h2{font:700 24px/1.2 var(--round);margin:14px 0 6px}
.empty .lede{margin:0 auto}
.empty .row{justify-content:center}
.empty .quiet{margin:20px 0 0}
.art{width:150px;max-width:100%;height:auto;fill:none;stroke-linecap:round}
.art .a0{fill:var(--bg);stroke:var(--line);stroke-width:2}
.art .a1,.art .a2,.art .a3{stroke-width:10}
.art .a1{stroke:var(--line)}.art .a2{stroke:var(--af)}.art .a3{stroke:var(--acc)}
.art .a4{fill:var(--acc-sf);stroke:var(--acc);stroke-width:2}
.art .a5{stroke:var(--acc);stroke-width:2.2}
.steps{list-style:none;counter-reset:s;padding:0;margin:24px auto 22px;max-width:480px;
text-align:left}
.steps li{counter-increment:s;display:grid;grid-template-columns:30px 1fr;gap:12px;
margin:0 0 14px;font-size:14.5px}
.steps li::before{content:counter(s);display:grid;place-items:center;width:30px;height:30px;
border-radius:50%;background:var(--acc-sf);color:var(--acc-tx);font:700 13px/1 var(--sans)}
.steps strong{display:block}.steps span{color:var(--mut)}
.done .steps,.panel .steps{margin:14px 0 0;max-width:none}
.done .steps li:last-child,.panel .steps li:last-child{margin-bottom:0}
/* small screens */
@media (max-width:640px){
.bar{padding:10px 16px}
.bar nav{margin-left:-11px;width:calc(100% + 11px)}
.bar nav a{padding:7px 8px}.bar nav a.me{padding:3px}.bar .mn{display:none}
main{padding:18px 16px 44px}
.proj>header,.proj>summary,.items>li,.proj>footer{padding-left:16px;padding-right:16px}
.side{flex-basis:100%;margin-left:28px}
.grp>.sub{padding:8px}
.twin{grid-template-columns:1fr}
.answer{padding:18px 16px}
.phead form{margin-left:0;width:100%}
.mem thead{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.mem,.mem tbody,.mem tr,.mem td{display:block}
.mem tr{padding:12px 0;border-bottom:1px solid var(--line)}
.mem tr:last-child{border-bottom:0}
.mem td{border:0;padding:2px 0}
.mem td form{justify-content:flex-start;margin-top:8px}
.mem td.jd::before{content:"Joined ";color:var(--mut)}
}
"""
)

# The sprite: each page carries it once; `icon()` draws one by same-document reference.
_ICONS = {
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "spark": '<path d="M12 3v4M12 17v4M3 12h4M17 12h4M6.3 6.3l2.5 2.5M15.2 15.2l2.5 2.5'
    'M6.3 17.7l2.5-2.5M15.2 8.8l2.5-2.5"/>',
    "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "repo": '<path d="M5 4.5A1.5 1.5 0 0 1 6.5 3H19v15H6.5A1.5 1.5 0 0 0 5 19.5v-15Z'
    'M5 19.5A1.5 1.5 0 0 0 6.5 21H19"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "out": '<path d="M14 4h6v6M20 4l-8 8M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7'
    'a1 1 0 0 1 1-1h5"/>',
    "pair": '<circle cx="9" cy="12" r="5"/><circle cx="15" cy="12" r="5"/>',
    "shield": '<path d="M12 3 5 6v5c0 4.5 3 8.3 7 10 4-1.7 7-5.5 7-10V6l-7-3Z"/>',
    "eye": '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z"/>'
    '<circle cx="12" cy="12" r="3"/>',
    "undo": '<path d="M9 14 4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/>',
    "laptop": '<rect x="4" y="5" width="16" height="11" rx="1.5"/><path d="M2 19h20"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "lock": '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "chat": '<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.4A8 8 0 1 1 21 12Z"/>',
    "bulb": '<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.7.5 1.1 1.3 1.1 2.2'
    'h5c0-.9.4-1.7 1.1-2.2A6 6 0 0 0 12 3Z"/>',
    "check": '<path d="m5 12 4 4 10-10"/>',
    "chev": '<path d="m9 6 6 6-6 6"/>',
    "stack": '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 13 9 5 9-5"/>',
}
SPRITE = Safe(
    '<svg class="sprite" width="0" height="0" aria-hidden="true" focusable="false">'
    + "".join(f'<symbol id="i-{k}" viewBox="0 0 24 24">{v}</symbol>' for k, v in _ICONS.items())
    + "</svg>"
)
_LOGO = Safe(
    '<svg class="logo" viewBox="0 0 24 24" aria-hidden="true"><rect x="1" y="1" width="22" '
    'height="22" rx="7"/><path d="M7 7v10M12 5v14M17 9v8"/></svg>'
)
_PAGE = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    '<meta name="color-scheme" content="light dark">'
    "<title>{} · Onthat</title><style>{}</style></head><body>{}"
    '<header class="bar"><a class="brand" href="/">{}Onthat</a>{}</header>'
    "<main>{}</main></body></html>"
)
_CURRENT = Safe(' aria-current="page"')

# The one script a page may run: it shows the Copy button on each command block and copies
# the command without its $ prompt (where a browser refuses, it selects it for ⌘C), saying so
# in a toast. On Setup, Install (which opens the join command in place, script or not) also
# copies the command and says so; a refused copy says to copy it from the page. It never hides
# anything. Checked by hand in a browser: there is no JS test rig.
# The CSP allows exactly this text, by its hash, so no other script (an injected one, an inline
# handler) runs. Without it the buttons stay hidden.
COPY_SCRIPT = (
    "function txt(pre){var c=pre.cloneNode(true);"
    "c.querySelectorAll('.p,button').forEach(function(e){e.remove()});return c.textContent.trim()}"
    "var t=document.createElement('div');t.className='toast';t.setAttribute('role','status');"
    "document.body.appendChild(t);"
    "function toast(m){t.textContent=m;t.classList.add('on');clearTimeout(t.k);"
    "t.k=setTimeout(function(){t.classList.remove('on')},2500)}"
    "document.querySelectorAll('pre.cmd').forEach(function(pre){"
    "var b=pre.querySelector('button.copy');if(!b)return;b.hidden=false;"
    "b.addEventListener('click',function(){"
    "navigator.clipboard.writeText(txt(pre)).then(function(){toast('Copied to clipboard');"
    "b.textContent='Copied';setTimeout(function(){b.textContent='Copy'},1500)},function(){"
    "var r=document.createRange();r.selectNodeContents(pre);var s=getSelection();"
    "s.removeAllRanges();s.addRange(r);b.textContent='Selected'})})});"
    "var go=document.getElementById('join-go'),join=document.getElementById('join');"
    "if(go&&join){go.addEventListener('click',function(){"
    "navigator.clipboard.writeText(txt(join.querySelector('pre.cmd'))).then(function(){"
    "toast('Copied to clipboard')},function(){toast('Copy the command below')})})}"
)
SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(COPY_SCRIPT.encode()).digest()).decode()


def cmd(*lines: Safe) -> Safe:
    """A command block: each line after a $ prompt, and a Copy button (hidden until the page's
    script shows it, so a page without the script has no dead button)."""
    shown = Safe("\n".join(str(tag('<span class="p">$ </span>{}', line)) for line in lines))
    return tag(
        '<pre class="cmd">{}<button class="copy" type="button" hidden>Copy</button></pre>', shown
    )


def page(
    title: str,
    body: Safe,
    *,
    nav: Iterable[tuple[str, str]] = (),
    here: str | None = None,
    me: tuple[int, str] | None = None,
    signed: str | None = None,
) -> str:
    """A whole page. `nav` is (href, label) pairs, `here` the href of the page it is on, `me`
    the signed-in member (id, name) shown as an avatar link to Me, and `signed` an email for
    someone signed in who is not a member yet."""
    links = [
        tag('<a href="{}"{}>{}</a>', href, _CURRENT if href == here else "", label)
        for href, label in nav
    ]
    if me is not None:
        member_id, name = me
        links.append(
            tag(
                '<a class="me" href="/me"{} aria-label="Me ({})">{}<span class="mn">{}</span></a>',
                _CURRENT if here == "/me" else "",
                name,
                avatar(member_id, name),
                name,
            )
        )
    top = tag('<nav aria-label="Main">{}</nav>', concat(links)) if links else Safe("")
    if signed:
        top = concat([top, tag('<span class="signed">Signed in as {}</span>', signed)])
    if 'class="cmd"' in body:  # only a page that shows a command runs the copy script
        body = concat([body, Safe(f"<script>{COPY_SCRIPT}</script>")])
    return tag(_PAGE, title, STYLE, SPRITE, _LOGO, top, body)
