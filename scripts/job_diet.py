#!/usr/bin/env python3
"""Muse job diet: audit scheduled AI jobs, propose hook conversions. Never applies changes.

Input is a local JSON export your Muse writes (see SKILL.md). This program does
not talk to Muse internals, does not estimate tokens, and never copies job
instruction bodies into its report. It counts AI starts, which is the number
you can actually verify, and keeps per-run weight as a separate rough signal.
"""
import argparse, json, re, sys
from collections import Counter
from datetime import date
from pathlib import Path

SIGNALS={
 "change": ["確認","チェック","見張り","変化","新着","到着","届い","無ければ","なければ","何もせず","静かに","知らせない","報告しない","check","watch","only if","no change"],
 "sync": ["同期","sync","refresh","json更新","データ更新","取得して","取り直"],
 "creative": ["日記","衣装づくり","画像づくり","ボイス生成","読み上げ","描い","創作","おすすめ動画","選定","diary"],
 "action": ["注文","発注","応募","削除","送信","購入","決済","投稿","整理して"],
 "browser": ["ブラウザ","browser","サイトを開","ページを開"],
 "image": ["画像","image","写真","スクリーンショット"],
 "mail": ["メール","gmail","outlook","mail"],
 "subagent": ["サブエージェント","subagent","委譲"],
 "blocker": ["位置","ログインが要","ログインして","コネクタ経由","スペースのアクション"],
 "scriptable_source": ["rss","api","json","cli","スクリプト","curl","d1","データベース","フィード"],
}
HIGH_RISK=["発注","決済","承認カード","事前承認","削除する","自動応募","二重注文"]

def runs_per_day(s):
    k=s.get("kind")
    if k=="interval":
        m=re.fullmatch(r"(\d+)\s*([smh])",str(s.get("every","")))
        if not m: return None
        n=int(m.group(1)); secs=n*{"s":1,"m":60,"h":3600}[m.group(2)]
        return 86400/secs if secs else None
    if k=="daily": return 1.0
    if k=="weekly": return len(s.get("dow") or [1])/7
    if k=="monthly": return len(s.get("dom") or [1])/30.44
    if k=="yearly": return 1/365.25
    if k=="runonce": return 0.0
    return None

def hits(text,words): return [w for w in words if w.lower() in text.lower()]

def classify(job,runs):
    text=" ".join(str(job.get(x) or "") for x in ("id","title","summary","body"))
    sig={k:hits(text,v) for k,v in SIGNALS.items()}
    reasons=[]; questions=[]
    for k,v in sig.items():
        if v: reasons.append(f"{k}の手がかり: {', '.join(v[:4])}")
    risk="high" if hits(text,HIGH_RISK) else "normal"
    if sig["creative"] and (runs is None or runs<=2):
        cat,conf="creative_judgment","medium"
    elif sig["action"] and runs is not None and runs<=1:
        cat,conf="creative_judgment","low"
    elif sig["change"] or sig["sync"]:
        if runs is not None and runs>=2:
            cat="change_check"
            conf="medium" if sig["scriptable_source"] else "low"
            if not sig["scriptable_source"]: questions.append("変化の確認先はスクリプトから読めるか（ログイン・コネクタ・端末情報が要るか）")
        else:
            cat,conf="batchable","low"
            questions.append("同じ時刻帯の他の確認とまとめても困らないか")
    elif sig["creative"] or sig["action"]:
        cat,conf="creative_judgment","low"
    else:
        cat,conf="ai_each_time","low"
        questions.append("この仕事の判断部分と定型部分の境目はどこか")
    if sig["blocker"] and cat=="change_check":
        conf="low"; questions.append("確認先に端末情報・ログイン・コネクタが要る気配がある。フックのスクリプト（秘密やコネクタ資格なし）から本当に読めるか先に試すこと")
    if risk=="high":
        questions.append("購入・削除・承認などが絡む。確認だけを切り出しても承認の紐付けや二重実行防止が壊れないか")
        if cat=="change_check": conf="low"
    if sig["action"] and cat=="change_check":
        questions.append("変化があった回の行動はAIに残す前提でよいか")
    return cat,conf,sig,reasons,questions,risk

def weight(job,sig):
    chars=len(job.get("body") or "") or int(job.get("body_chars") or 0)
    score=chars/1500 + (2 if sig["browser"] else 0)+(1.5 if sig["image"] else 0)+(1.5 if sig["subagent"] else 0)+(0.5 if sig["mail"] else 0)
    label="heavy" if score>=3.5 else "medium" if score>=1.5 else "light"
    return {"body_chars":chars,"score":round(score,2),"label":label,
            "browser":bool(sig["browser"]),"image":bool(sig["image"]),"subagent":bool(sig["subagent"])}

def tokens_of(job):
    t=((job.get("id") or "")+" "+(job.get("title") or "")).lower()
    return set(re.findall(r"[a-z0-9]+|[぀-ヿ一-鿿]{2,}",t))-{ "space","daily","check","watch","refresh"}

# ---------------------------------------------------------------------------
# Empty starts: an interval job whose own body throws some runs away.
#
# A job that fires every three hours and then says "only the 6/9/12/15/18/21
# runs count, exit immediately otherwise" still starts the AI eight times a
# day. Nobody chose the 0:00 and 3:00 starts; the schedule shape produced
# them. That makes this the rare saving that costs the owner nothing, because
# the number of real checks does not change. Protected jobs therefore still
# get this finding, while they never appear as "run it less often" candidates.
#
# The parser only reads clauses that actually look like a time guard. Times
# mentioned elsewhere (delivery slots, deadlines, "since last night at 21:00")
# must not become a guard. When a clause smells like a guard but no times can
# be pinned down, the result is "ambiguous" and a question, never a number.

GUARD_CUE=re.compile(r"(実行条件|時刻ガード|ガード|報告対象|実行対象|対象は|の回だけ|の回のみ|"
  r"でなければ|でない場合|以外は|そのまま終了|終了する|(?:回|間|時間帯|時刻)[^。]{0,6}だけ|だけ(?:実行|確認|動く|報告)|何もせず|何もしないで|スキップ|実行しない|"
  r"動かさない|平日|土日|週末|夜間|深夜|日中|営業時間|"
  r"\bonly\b|\bskip\b|\bunless\b|do nothing|\bexit\b|weekdays?|weekends?|business hours|"
  r"\bguard\b|allowed hours|active hours)",re.I)
# A clause has to be about clock time at all before it can be an ambiguous guard.
TIME_WORD=re.compile(r"(\d{1,2}\s*時|\d{1,2}:\d{2}|時刻|時間帯|夜間|深夜|日中|営業時間|偶数時|奇数時|"
  r"平日|土日|週末|\bhours?\b|\bam\b|\bpm\b|\bnight\b|\bdaytime\b|weekdays?|weekends?)",re.I)
NEGATED_ALLOW=re.compile(r"(でなければ|でない場合|以外は|以外では|\bunless\b|if (?:it is |it's )?not|not in\b)",re.I)
ALLOW_CUE=re.compile(r"(だけ|のみ|対象は|対象とする|\bonly\b|allowed|active hours)",re.I)
EXCLUDE_CUE=re.compile(r"(終了|スキップ|捨て|実行しない|動かさない|何もせず|何もしない|"
  r"\bskip\b|do nothing|\bexit\b|never run|don't run|do not run)",re.I)

def _clauses(body):
    # Lines first, then sentences. A guard and its times normally share a sentence.
    out=[]
    for line in re.split(r"\n+",body or ""):
        if line.lstrip().startswith("#"): continue   # a heading is not a guard
        for c in re.split(r"(?<=。)|(?<=[.!?])\s+",line):
            c=c.strip(" \t-・*#>")
            if c: out.append(c)
    return out

def _hm(h,m=0):
    h=int(h); m=int(m or 0)
    return (h%24)*60+m if 0<=h<=24 and 0<=m<60 else None

def _time_lists(clause):
    """Lists of clock times in one clause, as (minutes, hour_only) entries.

    Handles 6時・9時・12時, （6・8・10・22時台）, 06:00, 09:00 and 21:00,
    and English "6, 9, 12 and 21" when a clock word is nearby.
    """
    lists=[]
    # Japanese: a run of numbers joined by ・、, where 時 appears at least once.
    for m in re.finditer(r"(?:\d{1,2}(?::\d{2})?時?(?:台|分)?\s*(?:[・、,，/]|と|および|and)\s*)+\d{1,2}(?::\d{2})?時(?:台)?",clause):
        entries=[]
        for t in re.finditer(r"(\d{1,2})(?::(\d{2}))?",m.group(0)):
            v=_hm(t.group(1),t.group(2))
            if v is not None: entries.append((v,t.group(2) is None))
        if len(entries)>=2: lists.append(entries)
    if lists: return lists
    # Colon times, two or more.
    colon=[(_hm(m.group(1),m.group(2)),False) for m in re.finditer(r"\b(\d{1,2}):(\d{2})\b",clause)]
    colon=[c for c in colon if c[0] is not None]
    if len(colon)>=2: return [colon]
    # English bare hours, only with an explicit clock word so that counts and
    # durations elsewhere in the clause do not turn into times.
    if re.search(r"\b(at|hours?|runs?|o'clock)\b",clause,re.I):
        for m in re.finditer(r"\b(?:at|hours?)\s*:?\s*((?:\d{1,2}\s*(?:,|and|/)\s*)+\d{1,2})\b",clause,re.I):
            entries=[(_hm(x),True) for x in re.findall(r"\d{1,2}",m.group(1))]
            entries=[e for e in entries if e[0] is not None]
            if len(entries)>=2: lists.append(entries)
    if lists: return lists
    # A single named time still counts, e.g. "0時の回は終了する".
    single=[(_hm(m.group(1)),True) for m in re.finditer(r"(\d{1,2})時",clause)]
    single=[s for s in single if s[0] is not None]
    return [single] if single else []

def _one_time(text):
    m=re.search(r"(\d{1,2}):(\d{2})",text)
    if m: return _hm(m.group(1),m.group(2))
    m=re.search(r"(\d{1,2})\s*(?:時|am|pm|o'clock)",text,re.I)
    if m:
        h=int(m.group(1))
        if re.search(r"pm",text[m.start():m.end()+2],re.I) and h<12: h+=12
        return _hm(h)
    m=re.fullmatch(r"\s*(\d{1,2})\s*",text)
    return _hm(m.group(1)) if m else None

def _time_range(clause):
    """(start, end, end_exclusive) for 6時から21時まで / 09:00-18:00 / between 9 and 18."""
    pats=[r"(\d{1,2}(?::\d{2})?時?)\s*(?:から|〜|~|-|–|—)\s*(\d{1,2}(?::\d{2})?時?)\s*(?:まで|の間|間|未満)?",
          r"between\s+(\d{1,2}(?::\d{2})?(?:\s*[ap]m)?)\s+and\s+(\d{1,2}(?::\d{2})?(?:\s*[ap]m)?)",
          r"from\s+(\d{1,2}(?::\d{2})?(?:\s*[ap]m)?)\s+(?:to|until)\s+(\d{1,2}(?::\d{2})?(?:\s*[ap]m)?)"]
    for p in pats:
        m=re.search(p,clause,re.I)
        if not m: continue
        # A bare "3-4" with no clock marker anywhere is not a time range.
        if not re.search(r"(時|:|am|pm|between|from)",m.group(0),re.I): continue
        a,b=_one_time(m.group(1)),_one_time(m.group(2))
        if a is None or b is None: continue
        exclusive=bool(re.search(r"(未満|より前|\bbefore\b)",clause[m.end()-4:m.end()+8],re.I))
        return (a,b,exclusive)
    return None

def _in_range(t,rng):
    a,b,exclusive=rng
    end=b-1 if exclusive else b
    if a<=end: return a<=t<=end
    return t>=a or t<=end          # wraps past midnight, e.g. 22:00-06:00

def _matches(t,entries):
    return any(t//60==v//60 if hour_only else t==v for v,hour_only in entries)

def parse_time_guard(body):
    """Constraints a job body puts on its own start times.

    Returns dict with allow_lists / exclude_lists / allow_ranges /
    exclude_ranges / parity / days, plus ambiguous_clauses for guard-like
    text whose times could not be pinned down. Clause text stays internal;
    the report never quotes a job body.
    """
    g={"allow_lists":[],"exclude_lists":[],"allow_ranges":[],"exclude_ranges":[],
       "parity":None,"days":None,"ambiguous":0,"guard_clauses":0}
    for clause in _clauses(body):
        if not GUARD_CUE.search(clause) or not TIME_WORD.search(clause): continue
        if re.search(r"(締切|締め切り|deadline)",clause,re.I): continue
        g["guard_clauses"]+=1
        found=False
        if re.search(r"(平日|weekdays?)",clause,re.I) and re.search(r"(だけ|のみ|\bonly\b|以外)",clause,re.I):
            g["days"]="weekdays"; found=True
        elif re.search(r"(土日|週末|weekends?)",clause,re.I) and EXCLUDE_CUE.search(clause):
            g["days"]="weekdays"; found=True
        elif re.search(r"(土日|週末|weekends?)",clause,re.I) and re.search(r"(だけ|のみ|\bonly\b)",clause,re.I):
            g["days"]="weekends"; found=True
        if re.search(r"偶数時|even hours",clause,re.I): g["parity"]="even"; found=True
        if re.search(r"奇数時|odd hours",clause,re.I): g["parity"]="odd"; found=True
        # Polarity: "6時でなければ終了" allows 6; "0時の回は終了" excludes 0.
        if NEGATED_ALLOW.search(clause) or ALLOW_CUE.search(clause): polarity="allow"
        elif EXCLUDE_CUE.search(clause): polarity="exclude"
        else: polarity=None
        if polarity:
            rng=_time_range(clause)
            lists=_time_lists(clause)
            # A range already consumed its two endpoints; a two-entry list made
            # of exactly those endpoints is the range read twice.
            if rng:
                g[f"{polarity}_ranges"].append(rng); found=True
                lists=[l for l in lists if {v for v,_ in l}!={rng[0],rng[1]}]
            for l in lists:
                g[f"{polarity}_lists"].append(l); found=True
        if not found: g["ambiguous"]+=1
    return g

def interval_starts(schedule):
    """(start minutes in a day, note) for an interval schedule, or (None, why)."""
    s=schedule or {}
    if s.get("kind")!="interval": return None,"間隔ジョブではない"
    m=re.fullmatch(r"(\d+)\s*([smh])",str(s.get("every","")))
    if not m: return None,"間隔を読めない"
    secs=int(m.group(1))*{"s":1,"m":60,"h":3600}[m.group(2)]
    if secs<=0 or secs%60: return None,"1分未満・秒単位の間隔は対象外"
    step=secs//60
    if 1440%step:
        return None,f"{step}分間隔は1日を割り切らず、起動時刻が日ごとにずれていく"
    at=str(s.get("at") or "")
    mm=re.search(r"T(\d{2}):(\d{2})",at) or re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?",at)
    anchor=int(mm.group(1))*60+int(mm.group(2)) if mm else 0
    note=None if mm else "開始時刻が一覧にないため、0時を起点として計算した。実際の起点が違えば時刻はその分ずれる"
    return sorted({(anchor+i*step)%1440 for i in range(1440//step)}),note

def _fmt(t): return f"{t//60:02d}:{t%60:02d}"

def empty_starts(job):
    """How many of an interval job's starts its own body throws away."""
    starts,note=interval_starts(job.get("schedule"))
    if starts is None:
        g=parse_time_guard(job.get("body") or "")
        if note and "割り切" in note and (g["guard_clauses"]):
            return {"status":"ambiguous","reason":note+"。日次ジョブへの分け直しでは同じ間隔を再現できないので、"
                    "望む時刻を人間に聞くこと","questions":["起動時刻が日ごとにずれる間隔に時刻ガードがある。毎日同じ時刻に固定してよいか"]}
        return None
    g=parse_time_guard(job.get("body") or "")
    has=(g["allow_lists"] or g["exclude_lists"] or g["allow_ranges"] or
         g["exclude_ranges"] or g["parity"] or g["days"])
    if not has:
        if g["ambiguous"]:
            return {"status":"ambiguous","starts_per_day":len(starts),
              "reason":"時刻ガードらしき記述はあるが、対象の時刻を特定できない",
              "questions":["本文の時刻の条件は、結局どの時刻の回を実行したいという意味か（夜間・営業時間などの言葉を時刻に直してほしい）"]}
        return None
    def keeps(t):
        for l in g["allow_lists"]:
            if not _matches(t,l): return False
        for r in g["allow_ranges"]:
            if not _in_range(t,r): return False
        if g["parity"] and (t//60)%2!=(0 if g["parity"]=="even" else 1): return False
        for l in g["exclude_lists"]:
            if _matches(t,l): return False
        for r in g["exclude_ranges"]:
            if _in_range(t,r): return False
        return True
    kept=[t for t in starts if keeps(t)]
    dropped=[t for t in starts if t not in kept]
    days=g["days"]
    # Weekly arithmetic covers day-of-week guards without pretending a
    # weekend start and a weekday start are the same day.
    active_days=5 if days=="weekdays" else 2 if days=="weekends" else 7
    starts_week=len(starts)*7
    kept_week=len(kept)*active_days
    wasted_week=starts_week-kept_week
    if wasted_week<=0:
        return {"status":"guard_allows_all","starts_per_day":len(starts),
                "reason":"時刻ガードはあるが、スケジュールの全ての回を通している。空振りはない"}
    if not kept:
        return {"status":"ambiguous","starts_per_day":len(starts),
          "reason":"読み取れた時刻ガードだと全ての回が落ちてしまう。読み違いか、ジョブが実質止まっているかのどちらかなので断定しない",
          "questions":["このジョブは今も実際に仕事をしているか。時刻の条件の読み取りが合っているか確認してほしい"]}
    kind="weekly" if days else "daily"
    proposal={
      "schedule_kind":kind,
      "dow":["Mon","Tue","Wed","Thu","Fri"] if days=="weekdays" else ["Sat","Sun"] if days=="weekends" else None,
      "times":[_fmt(t) for t in kept],
      "job_count":len(kept),
      "steps":[
        "共通の手順は正本ファイルに1つだけ置き、各ジョブの本文は「正本を読んで、そのとおりに実行する。今回は◯時の回」という短い形にする。本文を時刻の数だけコピーすると、後で必ずずれる",
        "本文の時刻ガードは外す。回はジョブ自身が知っている形にすること。定時ジョブは数分早く起動することがあるので、「今が対象時刻でなければ終了」を残すと本筋の回を落とす",
        "元のジョブIDは削除せず、どれか1つの時刻に引き継ぐ。削除すると紐付いていた許可も消える",
        "新しいジョブには元の許可が付いていないので、ログインや送信を含む仕事では初回に承認カードが出ることがある。最初の回を見届けること",
        "新しいジョブを全部作って読み戻し確認してから元の間隔ジョブを切り替える。実行中の回を途中で殺さず、次の本筋の回が二重に走らない順序にすること",
        "元に戻す方法: 時刻ごとのジョブを無効化し、元の間隔スケジュールへ戻す。正本ファイルはそのまま使える"]}
    if len(kept)>12:
        proposal["caution"]=(f"分けると{len(kept)}件のジョブになる。空振りは消えるがジョブ一覧はその分だけ増えるので、"
                             "間隔そのものを見直すか、時刻を見るだけのスクリプトに寄せるかも一緒に考えること")
    return {"status":"detected","starts_per_day":len(starts),
      "kept_times":[_fmt(t) for t in kept],"dropped_times":[_fmt(t) for t in dropped],
      "days":days,"starts_per_week":starts_week,"kept_per_week":kept_week,
      "wasted_per_week":wasted_week,"wasted_per_day":round(wasted_week/7,2),
      "kept_per_day":round(kept_week/7,2),"ambiguous_clauses":g["ambiguous"],
      "anchor_note":note,"proposal":proposal,
      "questions":([note] if note else [])+
        (["時刻ガードらしき記述がもう1つあり、そちらは特定できなかった。読み取れた時刻で足りているか"] if g["ambiguous"] else [])}


def analyze(data):
    protected={p["id"]:p for p in data.get("protected",[])}
    jobs=[]
    for j in data.get("jobs",[]):
        runs=runs_per_day(j.get("schedule") or {})
        cat,conf,sig,reasons,qs,risk=classify(j,runs)
        is_agent=(j.get("execution_kind") or "agent")=="agent" and not j.get("system") and not j.get("heartbeat")
        prot=protected.get(j["id"])
        jobs.append({"id":j["id"],"title":j.get("title"),"enabled":bool(j.get("enabled",True)),
          "system":bool(j.get("system")),"heartbeat":bool(j.get("heartbeat")),
          "execution_kind":j.get("execution_kind") or "agent","agent_start":is_agent,
          "schedule":j.get("schedule"),"runs_per_day":runs,"category":cat,"confidence":conf,
          "reasons":reasons,"questions":qs,"risk":risk,"weight":weight(j,sig),
          "protected":prot,"summary":j.get("summary"),
          "empty_starts":empty_starts(j) if is_agent and j.get("enabled",True) else None})
    # similar pairs among user jobs
    sims=[]
    uj=[j for j in jobs if not j["system"] and not j["heartbeat"]]
    src={j["id"]:j for j in data.get("jobs",[])}
    for i,a in enumerate(uj):
        for b in uj[i+1:]:
            A,B=tokens_of(src[a["id"]]),tokens_of(src[b["id"]])
            if A and B:
                jac=len(A&B)/len(A|B)
                if jac>=0.45: sims.append({"a":a["id"],"b":b["id"],"similarity":round(jac,2)})
    active=[j for j in jobs if j["enabled"] and j["agent_start"] and (j["runs_per_day"] or 0)>0]
    candidates=[j for j in active if j["category"]=="change_check" and not j["protected"]]
    for j in candidates:
        j["savings"]={"upper_per_day":round(j["runs_per_day"],2),
          "note":"変化があった回はAIが起きるので、実際の削減はこれより少ない。変化の頻度を測るまで期待値は出さない。"}
    return {"exported_at":data.get("exported_at"),"jobs":sorted(jobs,key=lambda x:-(x["runs_per_day"] or 0)),
      "hooks":data.get("hooks",[]),"similar_pairs":sims,
      "totals":{"jobs":len(jobs),"user_jobs":len(uj),
        "system_jobs":sum(j["system"] for j in jobs),
        "space_action_jobs":sum(j["execution_kind"]=="space_action" for j in jobs),
        "space_action_runs_per_day":round(sum(j["runs_per_day"] or 0 for j in jobs if j["enabled"] and j["execution_kind"]=="space_action"),2),
        "disabled_user_jobs":sum(not j["enabled"] for j in uj),
        "runonce_user_jobs":sum((j["schedule"] or {}).get("kind")=="runonce" for j in uj),
        "agent_starts_per_day":round(sum(j["runs_per_day"] or 0 for j in active),2),
        "agent_starts_per_week":round(7*sum(j["runs_per_day"] or 0 for j in active),1),
        "protected_starts_per_day":round(sum(j["runs_per_day"] or 0 for j in active if j["protected"]),2),
        "hook_candidates":len(candidates),
        "empty_start_jobs":sum(1 for j in active if (j.get("empty_starts") or {}).get("status")=="detected"),
        "empty_starts_per_day":round(sum((j["empty_starts"] or {}).get("wasted_per_day",0) for j in active if (j.get("empty_starts") or {}).get("status")=="detected"),2),
        "empty_starts_per_week":sum((j["empty_starts"] or {}).get("wasted_per_week",0) for j in active if (j.get("empty_starts") or {}).get("status")=="detected"),
        "empty_start_ambiguous":sum(1 for j in active if (j.get("empty_starts") or {}).get("status")=="ambiguous"),
        "candidate_upper_per_day":round(sum(j["runs_per_day"] for j in candidates),2),
        "categories":dict(Counter(j["category"] for j in active))}}

CAT={"ai_each_time":"毎回AIが要る","change_check":"変化確認が中心","batchable":"まとめ読み候補","creative_judgment":"創作・判断"}

def _empty_section(r):
    L=["## 空振りの起動（決めた回数のまま消せる）","",
       "間隔ジョブの本文に時刻ガードがあって、夜中の回を本文の中で捨てている形です。誰もその回を選んでいません。スケジュールの形が作った回なので、確認の回数も時刻も変えずに起動だけ消せます。保護しているジョブにもこの指摘は出します。回数を減らす提案ではないからです。",""]
    found=[j for j in r["jobs"] if (j.get("empty_starts") or {}).get("status")=="detected"]
    amb=[j for j in r["jobs"] if (j.get("empty_starts") or {}).get("status")=="ambiguous"]
    if not found and not amb:
        return L+["空振りの起動は見つからなかった。時刻ガードのある間隔ジョブがないか、あっても全ての回を通している。",""]
    for j in found:
        e=j["empty_starts"]; p=e["proposal"]
        tag="（保護対象。回数は変えない）" if j["protected"] else ""
        L+=[f"### {j['title'] or j['id']} (`{j['id']}`){tag} — 1日{e['starts_per_day']}回起動して本筋は{e['kept_per_day']:g}回、空振り{e['wasted_per_day']:g}回/日（週間{e['wasted_per_week']}回）",
            f"- 本筋の時刻: {', '.join(e['kept_times'])}"+("（平日のみ）" if e["days"]=="weekdays" else "（土日のみ）" if e["days"]=="weekends" else ""),
            f"- 捨てている時刻: {', '.join(e['dropped_times']) or '時刻ではなく曜日の側で捨てている'}",
            f"- 修正案: {'曜日つき' if p['schedule_kind']=='weekly' else '日次'}ジョブ{p['job_count']}件へ分ける（{', '.join(p['times'])}）"]
        if p.get("caution"): L.append(f"- 注意: {p['caution']}")
        L+=[f"  - {s}" for s in p["steps"]]
        L+=[f"- 人間に聞く点: {q}" for q in e["questions"]]
        L+=[""]
    for j in amb:
        e=j["empty_starts"]
        L+=[f"### {j['title'] or j['id']} (`{j['id']}`) — 特定できない",
            f"- {e['reason']}"]
        L+=[f"- 人間に聞く点: {q}" for q in e.get("questions",[])]
        L+=[""]
    return L


def report(r):
    t=r["totals"]; L=["# Museジョブ棚卸し","",
      f"- ジョブ {t['jobs']}件（自分のもの{t['user_jobs']}、システム{t['system_jobs']}、スペースアクション{t['space_action_jobs']}）",
      f"- **AIの定時起動は1日あたり約{t['agent_starts_per_day']}回、1週間で約{t['agent_starts_per_week']}回**（単発とシステムとスペースアクションを除く）",
      f"- スペースアクションは1日{t['space_action_runs_per_day']}回動くが、スケジューラがAIを起こすわけではない。アクションの内側でAIを呼んでいるかはこの一覧からは分からない",
      f"- 無効化されたままの自分のジョブ {t['disabled_user_jobs']}件、単発 {t['runonce_user_jobs']}件",
      f"- 保護対象の起動 {t['protected_starts_per_day']}回/日は削減候補に入れていない",
      f"- **空振りの起動 {t.get('empty_starts_per_day',0)}回/日（週間{t.get('empty_starts_per_week',0)}回、{t.get('empty_start_jobs',0)}件）**。確認の回数を変えずに消せる分で、保護対象も含む","",
      "トークン数は推定していない。起動回数と、1回あたりの重さの目安（指示文の長さ、ブラウザ・画像・委譲の有無）を分けて見ること。","","## 起動回数順","",
      "| 回/日 | ジョブ | 分類 | 確信度 | 重さ | 指示文 | 保護 |","|---|---|---|---|---|---|---|"]
    for j in r["jobs"]:
        if j["system"] or not j["enabled"] or not j["runs_per_day"]: continue
        L.append(f"| {j['runs_per_day']:.2f} | {j['title'] or j['id']} (`{j['id']}`) | {CAT[j['category']] if j['agent_start'] else j['execution_kind']} | {j['confidence']} | {j['weight']['label']} | {j['weight']['body_chars']}字 | {'保護' if j['protected'] else ''} |")
    L+=[""]+_empty_section(r)
    L+=["## フック化候補（回数や起こし方を変える提案。自動適用しない）",""]
    cands=[j for j in r["jobs"] if j.get("savings")]
    if not cands: L.append("候補はない。")
    for j in cands:
        L+=[f"### {j['title'] or j['id']} — 上限で{j['runs_per_day']:.1f}回/日、1週間で{j['runs_per_day']*7:.0f}回",
            f"- 根拠: {'; '.join(j['reasons'])}",f"- 確信度 {j['confidence']}、リスク {j['risk']}、1回の重さ {j['weight']['label']}",
            f"- 削減の読み方: {j['savings']['note']}"]
        L+=[f"- 人間に聞く点: {q}" for q in j["questions"]]
        L+=["- 元に戻す方法: フックを無効化し、元の定時ジョブを有効化し直す。移行時にジョブ定義を消さないこと。",""]
    L+=["## 保護しているもの",""]
    for j in r["jobs"]:
        if j["protected"]: L.append(f"- `{j['id']}`（{j['runs_per_day'] or 0:.1f}回/日）: {j['protected'].get('purpose','')} / {j['protected'].get('decision','')}")
    L+=["","## 似ている組・長い指示文・無効化されたまま",""]
    L+=[f"- 似ている: `{s['a']}` と `{s['b']}`（名前の一致 {s['similarity']}）" for s in r["similar_pairs"]] or ["- 名前から言える重複はない"]
    for j in r["jobs"]:
        if j["agent_start"] and j["weight"]["body_chars"]>=3000: L.append(f"- 指示文が長い: `{j['id']}` {j['weight']['body_chars']}字、{j['runs_per_day'] or 0:.2f}回/日")
        if not j["enabled"] and not j["system"]: L.append(f"- 無効化されたまま: `{j['id']}`")
    L+=["","分類は言葉の手がかりからの仮説で、断定ではない。適用は1件ずつ、用途を確認してから。"]
    return "\n".join(L)+"\n"

def main():
    ap=argparse.ArgumentParser(description=__doc__); sub=ap.add_subparsers(dest="cmd",required=True)
    p=sub.add_parser("analyze"); p.add_argument("input"); p.add_argument("--json"); p.add_argument("--report")
    a=ap.parse_args()
    r=analyze(json.loads(Path(a.input).read_text()))
    if a.json: Path(a.json).write_text(json.dumps(r,ensure_ascii=False,indent=2))
    text=report(r)
    if a.report: Path(a.report).write_text(text)
    else: print(text)
if __name__=="__main__": main()
