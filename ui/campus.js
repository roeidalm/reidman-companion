"use strict";
const $ = (sel) => document.querySelector(sel);
const main = $("#main"),
  modal = $("#modal"),
  dialog = $("dialog");
const portal = "https://students.reidman.co.il/Portals/student/login";
const college = "https://www.reidman.co.il/";
const help = "https://land.reidman.co.il/service-ticket/?source=6";
const moodle = "https://moodle.reidman.co.il/";
const sprig = `<svg viewBox="0 0 200 245" class="sprig" aria-hidden="true">
<g fill="none" stroke="#a2d9bf" stroke-width="2">
<path d="M12 252Q84 113 168 10M40 204Q2 132 29 78Q61 131 40 204ZM75 147Q52 69 86 29Q112 78 75 147ZM111 92Q105 35 166 11Q159 64 111 92ZM45 201Q107 133 184 170Q144 218 45 201ZM79 142Q142 72 191 92Q165 142 79 142Z"/>
<path d="M40 202L29 78M75 147L86 30M45 201L184 170M79 142L191 92" opacity=".6"/></g>
<g fill="#e6b869"><circle cx="123" cy="189" r="5"/><circle cx="141" cy="195" r="4"/><circle cx="134" cy="175" r="6"/></g></svg>`;
const kinds = { lesson: "שיעור", exam: "מבחן", deadline: "הגשה" };
const sources = { manual: "ידני", demo: "הדגמה", app: "אפליקציה", portal: "פורטל", moodle: "Moodle", registration: "מערכת ההרשמה", notice: "הודעת המכללה" };
const esc = (value) =>
  String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
const external = (label, href) =>
  `<a href="${href}" target="_blank" rel="noopener noreferrer">${label} <span aria-hidden="true">↗</span></a>`;
const iso = (day) => day.toISOString().slice(0, 10);
const zone = "Asia/Jerusalem";
function today() {
  return new Intl.DateTimeFormat("sv-SE", { timeZone: zone }).format(new Date());
}
const dayOf = (d) => new Date(d + "T12:00:00Z");
const shift = (d, n) => iso(new Date(+dayOf(d) + 86400000 * n));
const fmt = (date, options) => dayOf(date).toLocaleDateString("he-IL", { ...options, timeZone: zone });
const dateLabel = (d) => fmt(d, { day: "numeric", month: "long", weekday: "long" });
const time = (s) => s.slice(11, 16);
const nowEvents = () => state.events.filter((e) => e.status === "confirmed");
const download = (e) => "/api/calendar.ics?event_id=" + e.id;
function calendarAction(event) {
  const link = state.calendar_links[event.id];
  if (link === "linked") {
    const path = event.start.slice(0, 10).replaceAll("-", "/");
    return external("פתיחה ביומן Google", "https://calendar.google.com/calendar/u/0/r/day/" + path);
  }
  if (link) return "<small>ממתין לאימות ביומן Google</small>";
  return `<a href="${download(event)}" download>ייצוא ליומן ↓</a>`;
}
function calendarNotice() {
  const managed = nowEvents().filter((event) => state.calendar_links[event.id]);
  if (!managed.length) return "הלוח כולל אירועים שהוספת או ייבאת.";
  const linked = managed.filter((event) => state.calendar_links[event.id] === "linked").length;
  return `${linked} מתוך ${managed.length} אירועים מנוהלים מקושרים ליומן Google. אירועים שסומנו כמתוכננים ממתינים לאימות מול המכללה.`;
}
let selected = today(),
  state = null,
  toastTimer,
  canDemo = false, canAccess = false;
function notify(msg) {
  const target = dialog.open ? $("#notice") : $("#toast");
  if (!target) return;
  target.textContent = msg;
  target.hidden = false;
  if (!dialog.open) {
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (target.hidden = true), 4200);
  }
}
function show(body) {
  modal.innerHTML = body + '<p id="notice" role="alert" class="bad" hidden></p>';
  dialog.showModal();
}
dialog.addEventListener("close", () => modal.replaceChildren());
$(".close").onclick = () => dialog.close();
async function api(path, data, method = data ? "POST" : "GET") {
  const r = await fetch("/api/" + path, {
    method,
    headers: { "X-Companion": "1", "Content-Type": "application/json" },
    body: data ? JSON.stringify(data) : undefined,
  });
  if (!r.ok) {
    const err = new Error();
    err.status = r.status;
    throw err;
  }
  return r.json();
}
function failed(error) {
  if (error.status === 401 && state) {
    dialog.close();
    state = null;
    render();
  }
  notify(
    {
      401: "נדרשת הזמנה חדשה או כניסה מחדש.",
      403: "הפעולה אינה זמינה בחשבון זה.",
      409: "האירוע כבר קיים או שהתצוגה השתנתה. יש לבדוק שוב.",
      413: "הקובץ גדול מדי.",
      422: "יש לבדוק את הנתונים ואת זמני ההתחלה והסיום.",
    }[error.status] || "לא ניתן להשלים את הפעולה. נסו שוב.",
  );
}
async function refresh() {
  state = await api("home");
  render();
}
function welcome() {
  main.innerHTML = `<div class="welcome"><section class="focus">${sprig}<h1>השבוע שלך ברידמן</h1>
    <p>שיעורים, מבחנים והגשות בלוח אחד, עם מקום להכין פנייה למכללה.</p></section>
    <form class="stack" id="login">${canAccess ? '<button type="button" data-action="access">כניסה דרך Cloudflare Access</button>' : ''}<h2>כניסה עם הזמנה</h2>
    <label>קוד הזמנה לעלה<input name="code" type="password" required autocomplete="off" minlength="32" maxlength="100" dir="ltr"></label>
    <details><summary>טעינת הזמנה מקובץ</summary>
    <label>קובץ הזמנה לעלה<input type="file" id="invite-file" accept=".txt,text/plain"></label>
    <small>הקוד נטען במכשיר. רק לחיצה על כניסה תשלח אותו לשרת.</small></details>
    <small>יש להזין רק קוד שנוצר עבור עלה. אין להזין תעודת זהות או סיסמה של המכללה.</small>
    <button>כניסה</button>${canDemo ? '<button type="button" data-action="demo" class="secondary">סיור עם נתוני הדגמה</button>' : ""}</form></div>`;
}
function changeLog() {
  const changes = state.changes || [];
  if (!changes.length) return "";
  const action = { create: "נוסף", update: "עודכן", cancel: "בוטל", restore: "הוחזר" };
  const slot = (a, b) => `<bdi>${a.slice(0, 10)} · ${time(a)}${a === b ? "" : "–" + time(b)}</bdi>`;
  const items = changes.map((change) => {
    const e = state.events.find((event) => event.id === change.id);
    if (!e) return "";
    const { start, end, old_start, old_end } = change;
    const previous = old_start && (old_start !== start || old_end !== end)
      ? `<small>קודם לכן ${slot(old_start, old_end)}</small>` : "";
    return `<li class="${change.action}"><span class="tag">${action[change.action]}</span>
      <strong>${esc(e.title)}</strong><div>${slot(start, end)}</div>${previous}
      ${change.moved ? "<small>המיקום השתנה</small>" : ""}${change.renamed ? "<small>שם האירוע השתנה</small>" : ""}
      <small>נקלט ב־${israelTime(change.seen)} · ${sources[e.source]}</small></li>`;
  });
  return `<section class="panel"><h2>מה השתנה בלוח</h2><ol class="changes">${items.slice(0, 3).join("")}</ol>
    ${items.length > 3 ? `<details><summary>עוד ${items.length - 3} שינויים</summary><ol class="changes">${items.slice(3).join("")}</ol></details>` : ""}</section>`;
}
function week() {
  const current = nowEvents(),
    start = shift(selected, -dayOf(selected).getUTCDay());
  const rows = current.filter((e) => e.start.slice(0, 10) === selected);
  const exam = current.find((e) => e.kind !== "lesson" && new Date(e.end) >= new Date());
  const days = Array.from({ length: 7 }, (_, i) => {
    const d = shift(start, i),
      items = current.filter((e) => e.start.startsWith(d));
    return `<button class="day" aria-label="${dateLabel(d)} · ${items.length} אירועים" data-day="${d}" aria-pressed="${d === selected}">
    ${d === today() ? "היום" : ["א׳", "ב׳", "ג׳", "ד׳", "ה׳", "ו׳", "ש׳"][i]}
    <strong>${Number(d.slice(-2))}</strong><span class="dots">${items
      .slice(0, 4)
      .map((e) => `<i class="${e.kind}"></i>`)
      .join("")}</span></button>`;
  }).join("");
  main.innerHTML = `<div class="between intro"><div><h1>לוח הלימודים שלי</h1><p>${state.demo ? "נתונים לדוגמה בלבד. יציאה תמחק את השינויים." : calendarNotice()}</p></div>
 <div class="actions">${state.cloud?.portal && !["reauth", "otp", "waiting"].includes(state.cloud.portal.status) ? '<button class="secondary" data-action="portal-check">עדכון מהפורטל</button>' : ""}
 ${current.length ? '<a class="action secondary" href="/api/calendar.ics" download>↓ ייצוא ליומן</a>' : ""}
 <button data-action="add">＋ הוספת אירוע</button></div></div>
 <div class="layout"><section class="panel">
 <div class="between"><h2>${fmt(selected, { month: "long", year: "numeric" })}</h2><div class="date">
 <button class="plain" data-day="${shift(selected, -7)}" aria-label="שבוע קודם">→</button>
 <button class="plain" data-day="${today()}">היום</button>
 <button class="plain" data-day="${shift(selected, 7)}" aria-label="שבוע הבא">←</button></div></div>
 <div class="weekbar">${days}</div>
 <div class="between"><h3>${dateLabel(selected)}</h3><small>שעון ישראל</small></div>
 ${
   rows
     .map(
       (e) => `<div class="event ${e.kind}">
 <div class="time" dir="ltr"><b>${time(e.start)}</b><small>${e.start === e.end ? "" : time(e.end)}</small></div>
 <div class="info"><div class="line"><h3>${esc(e.title)}</h3><span class="tag">${kinds[e.kind]}</span></div><p>${esc(e.location) || sources[e.source]}</p></div>
 <button class="plain" data-event="${e.id}">פרטים</button></div>`,
     )
     .join("") || '<p class="empty">אין אירועים ביום הזה.</p>'
 }
 <small>הייצוא יוצר קובץ חד־פעמי של כל האירועים הפעילים. ייבוא שלו ליומן שכבר מקושר עלול ליצור כפילויות.</small>
 </section><aside class="stack">
 ${
   exam
     ? `<section class="focus">${sprig}<span class="tag">${exam.kind === "exam" ? "המבחן הקרוב" : "ההגשה הקרובה"}</span>
 <h2>${esc(exam.title)}</h2><p>${dateLabel(exam.start.slice(0, 10))} · ${time(exam.start)}</p>
 <p>${esc(exam.location)}</p>${calendarAction(exam)}</section>`
     : ""
 }
 ${changeLog()}
 <section class="panel"><h2>גישה מהירה</h2><div class="list">
 <a href="#drafts">פנייה למכללה <span>←</span></a>
 ${state.courses?.length ? `<a href="#services">הקורסים שלי ב־Moodle (${state.courses.length}) <span>←</span></a>` : external("Moodle", moodle)}
 ${external("פורטל הסטודנטים", portal)}
 <a href="#connect">ייבוא והרשאות <span>←</span></a></div></section>
 </aside></div><details><summary>כל המועדים בלוח</summary>
 <div class="list">${current.map((e) => `<button data-day="${e.start.slice(0, 10)}">${esc(e.title)} · ${kinds[e.kind]} <bdi>${e.start.slice(0, 10)} · ${time(e.start)}</bdi></button>`).join("") || "אין אירועים"}</div></details>`;
}
const ticketStates = { submitted: "ממתינה למענה", processing: "בטיפול", answered: "התקבל מענה", closed: "נסגרה" };
const replyChannels = { app: "אפליקציית רידמן", email: "דוא״ל", phone: "טלפון", sms: "מסרון" };
function replySource(source) {
  if (source === "messages") return "הודעה אישית";
  if (source === "portal") return "בקשות שהוגשו";
  return "תיעוד ידני · " + (replyChannels[source.slice(7)] || "ערוץ אחר");
}
function replyForm(draft, email = null) {
  const statuses = Object.keys(ticketStates).slice(Math.max(0, Object.keys(ticketStates).indexOf(draft.state)));
  show(`<form id="record-reply" class="stack" autocomplete="off" data-id="${draft.id}" data-ref="${esc(draft.reference || "")}">
    <h2>תיעוד תשובה שהתקבלה</h2>
    <b>${esc(draft.subject)} ${draft.reference ? `· <bdi>${esc(draft.reference)}</bdi>` : ""}</b>
    ${email ? `<small>יש לבדוק את תוכן ההודעה ואת זהות השולח לפני השמירה. ${email.truncated ? "מוצגים 5,000 התווים הראשונים." : ""}</small>
      ${draft.reference ? "" : `<label class="consent"><input type="checkbox" name="link_reference" value="${esc(email.reference)}" required><span>שיוך אסמכתה <bdi>${esc(email.reference)}</bdi> לפנייה הזאת</span></label>`}` :
      `<details><summary>ייבוא תשובה מקובץ דוא״ל</summary>
      <p>רק הקובץ שנבחר יועבר לשרת הפרטי לתצוגה מקדימה. הקובץ עצמו לא יישמר. יש לבחור הודעה מרידמן עם מספר פנייה מפורש.</p>
      <label>קובץ EML עד 375 ק״ב<input type="file" id="email-file" accept=".eml,message/rfc822"></label>
      <button type="button" class="secondary" data-action="email-preview">טעינה לתצוגה מקדימה</button></details>`}
    <label>איפה התקבלה התשובה?<select name="channel" required><option value="">בחירה</option>
      ${Object.entries(replyChannels).map(([key, label])=>`<option value="${key}">${label}</option>`).join("")}</select></label>
    <label>מצב הפנייה<select name="state">${statuses.map(key =>
      `<option value="${key}" ${key === "answered" ? "selected" : ""}>${ticketStates[key]}</option>`).join("")}</select></label>
    <label>תוכן התשובה או סיכום השיחה<textarea name="body" rows="5" maxlength="5000" required></textarea></label>
    <small>התיעוד יישמר בחשבון שלך בלבד. אין להדביק קודי אימות, מספרי זהות או מידע רפואי.</small>
    <button>שמירת התשובה</button></form>`);
  if (email) {
    const fields = $("#record-reply").elements;
    fields.channel.value = "email";
    fields.body.value = email.body;
    fields.state.value = statuses.includes(email.state) ? email.state : "";
    if (!fields.state.value) fields.state.add(new Option("בחירת מצב", "", true, true), 0);
    fields.state.required = true;
  }
}
const deliveryLabels = { submitted: "התקבלה אסמכתה", unknown: "נדרש בירור", acknowledged: "ממתינה לאסמכתה" };
function ticketLabel(d) {
  return ticketStates[d.state] || deliveryLabels[d.delivery] || "טיוטה";
}
function tracking(draft) {
  if (!draft) return "";
  const inbox = state.cloud?.inbox;
  const history = draft.history || [];
  const synced = draft.auto_tracking && state.cloud?.portal;
  const records = history.map((entry) =>
    `<article class="reply"><div class="between"><b>${esc(replySource(entry.source))}</b>
    ${entry.state ? `<span class="tag">${ticketStates[entry.state]}</span>` : ""}</div>
    <small>נקלט ב־${israelTime(entry.seen)}</small>
    ${entry.body ? `<p class="ticket-content">${esc(entry.body)}</p>` : ""}</article>`).join("");
  const auto = synced ? `<p>השרת בודק בקשות והודעות אישיות בפורטל לפי מספר הפנייה. אפשר לתעד תשובה שהתקבלה בערוץ אחר.</p>
    ${inbox?.status && inbox.status !== "ok" ? '<p class="course-note">בדיקת ההתכתבות לא הושלמה. ייתכנו תשובות נוספות בפורטל.</p>' : ""}
    ${inbox?.checked ? `<small>בדיקת פניות אחרונה ב־${israelTime(inbox.checked)}</small>` : ""}
    <button class="secondary" data-action="portal-check">בדיקת תשובות עכשיו</button>` :
    draft.state && draft.state !== "closed" && state.cloud?.portal ? "<small>מעקב ידני בלבד. לסריקת הפורטל נדרשת אסמכתה ייחודית של 3 עד 36 תווים הכוללת ספרה, באותיות לועזיות, ספרות ומקפים.</small>" : "";
  const manual = draft.delivery === "submitted" ? "" : `<form id="tracking" data-id="${draft.id}" class="stack">
    <h3>${draft.reference ? "עדכון ידני" : "יש לך אסמכתה מהמכללה?"}</h3>
    <label>מספר פנייה<input required maxlength="64" name="reference" autocomplete="off" ${draft.reference && history.length ? "readonly" : ""} value="${esc(draft.reference || "")}"></label>
    <label>מצב הפנייה<select name="state">${Object.entries(ticketStates).map(([key, label]) =>
      `<option value="${key}" ${draft.state === key ? "selected" : ""}>${label}</option>`).join("")}</select></label>
    <div class="actions"><button>שמירת מעקב</button>
    ${draft.state ? `<button class="plain" type="button" data-action="untrack">${draft.delivery ? "הסרת מעקב" : "חזרה לטיוטה"}</button>` : ""}</div>
  </form>`;
  return `<section id="tracking-panel" class="panel stack">
    <div class="between"><h2>מעקב ותשובות</h2><span class="tag">${ticketLabel(draft)}</span></div>
    ${draft.reference ? `<b>מספר פנייה <bdi>${esc(draft.reference)}</bdi></b>` : ""}
    ${draft.attempted ? `<small>ניסיון שליחה ב־${israelTime(draft.attempted)}</small>` : ""}
    ${draft.delivery && !draft.reference ? `<p class="course-note">${draft.delivery === "acknowledged" ? "הטופס הציג אישור ללא מספר פנייה." : "לא ניתן לוודא אם הפנייה נקלטה."} השליחה החוזרת חסומה. יש לבדוק בפורטל או במייל ולהוסיף את האסמכתה שהתקבלה.</p>` : ""}
    ${records || (draft.reference ? "<p>אין עדיין עדכון תואם.</p>" : "")}
    ${state.cloud && (draft.state || draft.delivery) ? '<button class="secondary" data-action="record-reply">תיעוד תשובה שהתקבלה</button>' : ""}
    ${auto}${manual}</section>`;
}
function previewForm(id, preview) {
  const data = preview.form;
  const options = (values) => '<option value="">בחירה</option>' + values.map(v=>`<option>${esc(v)}</option>`).join("");
  const extras = data.extras.map((item) => {
    const name = `name="extra_${esc(item.key)}" ${item.required ? "required" : ""}`;
    return `<label>${esc(item.label)}${item.required ? "" : " (רשות)"}
      ${item.options.length ? `<select ${name}>${options(item.options)}</select>` : `<input ${name} maxlength="140">`}</label>`;
  }).join("");
  show(`<form class="stack" id="send-ticket" data-id="${id}" autocomplete="off">
    <h2>שליחה למזכירות הסטודנטים</h2>
    <div><b>${esc(data.topic)} · ${esc(data.reason)}</b><p class="ticket-content">${esc(preview.description)}</p></div>
    <p>הפנייה תישלח דרך הטופס של רידמן עם תעודת הזהות של חשבון הפורטל ופרטי הקשר שלמטה. פרטי הקשר אינם נשמרים כאן.</p>
    <div class="ticket-pair"><label>שם פרטי<input name="firstName" required maxlength="70"></label>
      <label>שם משפחה<input name="lastName" required maxlength="70"></label></div>
    <label>כתובת המייל של חשבון Google המחובר<input name="email" type="email" dir="ltr" maxlength="254" required></label>
    <label>טלפון ללא מקפים<input name="phone" type="tel" dir="ltr" inputmode="numeric" required pattern="0[0-9]{8,9}"></label>
    <label>קמפוס<select name="campus" required>${options(data.campuses)}</select></label>${extras}
    ${data.attachments ? `<label>מסמך תומך (רשות)<input type="file" name="document" accept="${data.attachments.extensions.map(v=>"."+v).join(",")}"></label>
      <small>קובץ אחד עד 2 מ״ב · <bdi>${esc(data.attachments.extensions.join(", "))}</bdi>. הקובץ יועבר למכללה בשם כללי בזמן השליחה בלבד. תוכן הקובץ והמידע המוטבע בו יועברו כפי שהם.</small>
      <div id="file-approval" hidden><label class="consent"><input type="checkbox" name="approveFile"><span>אני מאשר/ת לצרף את הקובץ <bdi></bdi> לפנייה הזאת.</span></label></div>` : ""}
    <label class="consent"><input type="checkbox" name="consent" required><span>קראתי והסכמתי ל${external("מדיניות הפרטיות של רידמן","https://lp.reidman.co.il/privacypolicy")} לצורך שליחת הפנייה הזו.</span></label>
    <button>אישור ושליחה למכללה</button>
    <small>התצוגה תקפה לעשר דקות. שליחה זו פותחת פנייה אמיתית.</small></form>`);
  const form = $("#send-ticket");
  form.proof = preview.proof;
  if (data.attachments) {
    const picker = form.elements.document, approve = form.elements.approveFile;
    picker.onchange = () => {
      const file = picker.files[0];
      approve.checked = false;
      approve.required = !!file;
      form.elements.consent.checked = false;
      $("#file-approval").hidden = !file;
      $("#file-approval bdi").textContent = file?.name || "";
      const valid = !file || (file.size && file.size <= data.attachments.max_bytes &&
        data.attachments.extensions.includes(file.name.split(".").pop().toLowerCase()));
      picker.setCustomValidity(valid ? "" : "יש לבחור קובץ מהסוגים הרשומים בגודל עד 2 מ״ב.");
      if (!valid) picker.reportValidity();
    };
  }
}
function draftPanel(id) {
  const draft = state.drafts.find((d) => d.id === id);
  const locked = draft?.state || draft?.delivery;
  const connected = !!state.cloud?.portal;
  main.innerHTML = `<h1>פניות למכללה</h1><p>${connected ? "בחרו סיבה ושמרו טיוטה כדי לבדוק את אפשרויות השליחה. לפני שליחה יוצגו פרטי הפנייה לאישור." : "אפשר להכין טיוטה ולהשלים את השליחה בטופס הרשמי."}</p>
 <div class="layout"><div class="stack"><form id="draft" data-id="${id || ""}" class="panel stack">
 <h2>${locked ? "נוסח הפנייה" : draft ? "עריכת טיוטה" : "פנייה חדשה"}</h2>
 <label>תחום<select name="category">${Object.entries(state.topics)
   .map(([key, [label]]) => `<option value="${esc(key)}">${esc(label)}</option>`)
   .join("")}</select></label>
 <label id="sub-label">סיבת הפנייה<select name="sub"></select></label>
 <label>נושא<input name="subject" required maxlength="120" value="${esc(draft?.subject || "")}"></label>
 <label>תוכן הפנייה<textarea name="body" required maxlength="3000" rows="5">${esc(draft?.body || "")}</textarea></label>
 ${locked ? "" : "<small>אין לכלול בתוכן מספרי זהות, סיסמאות או מידע רפואי.</small>"}
 <div class="actions"><button ${locked ? "hidden disabled" : ""} class="${draft?.can_prepare && connected ? "secondary" : ""}">שמירת טיוטה</button>
 ${connected && draft?.can_prepare ? '<button type="button" data-action="prepare-ticket">בדיקה לפני שליחה</button>' : ""}
 <button type="button" class="secondary" data-action="copy">העתקת נוסח</button>
 ${draft ? `<button type="button" class="plain danger" data-remove="${id}">מחיקה</button>` : ""}</div>
 ${connected && draft && !draft.can_prepare && !locked ? "<small>אם לא נבחרה סיבה, יש לבחור אותה ולשמור. למסלולים מיוחדים יש להמשיך בטופס הרשמי.</small>" : ""}
 ${locked ? "" : external("פתיחת טופס הפניות של המכללה", help)}</form>${tracking(draft)}</div>
 <section class="panel"><div class="between"><h2>הפניות שלי</h2><button class="plain" data-action="new">＋ חדשה</button></div>
 <div class="list">${state.drafts.map((d) => `<button data-draft="${d.id}"><span>${esc(d.subject)}</span> <small>${ticketLabel(d)}${d.history?.length ? " · " + d.history.length + " עדכונים" : ""}</small></button>`).join("") || "אין עדיין טיוטות"}</div></section></div>`;
  const { category, sub } = $("#draft").elements;
  const [key, choice] = (draft?.category || "academic").split(":");
  if (Object.hasOwn(state.topics, key)) category.value = key;
  function refreshChoices() {
    const choices = state.topics[category.value][1];
    $("#sub-label").hidden = !choices.length;
    sub.innerHTML =
      '<option value="">בחירה בהמשך</option>' + choices.map((v) => `<option>${esc(v)}</option>`).join("");
  }
  refreshChoices();
  if (choice) sub.value = choice;
  category.onchange = refreshChoices;
  if (locked) {
    for (const el of document.querySelectorAll("#draft select, #draft input, #draft textarea")) el.disabled = true;
  }
  if (draft && !locked) {
    $("#draft").oninput = () => {
      $("#tracking-panel").hidden = true;
      const send = $('[data-action="prepare-ticket"]');
      if (send) send.hidden = true;
    };
  }
  if ($("#tracking")) $("#tracking").oninput = () => { $("#tracking").dataset.dirty = "yes"; };
}
function portalRegistration(link) {
  const reason = {
    no_match:"בקטלוג Moodle לא נמצאה התאמה לשנה ולקבוצה שלך.",
    needs_access:"אתר הקורס נמצא, אך אין כרגע גישה לתוכן שלו.",
    ambiguous:"נמצאה יותר מהתאמה אחת בקטלוג Moodle.",
    unverified:"לא ניתן היה לאמת את הקישור בקטלוג Moodle.",
  }[link.catalog_status] || "הקישור ל־Moodle טרם אומת.";
  return `<article class="record"><div class="between"><strong>${esc(link.name)}</strong>
    <span class="tag">מסונכרן מהפורטל</span></div>
    <small>שנת ${esc(link.year)} · קורס <bdi>${esc(link.code)}</bdi> · קבוצה <bdi>${esc(link.group)}</bdi></small>
    <p>${reason} מועדי מטלות מ־Moodle עדיין אינם זמינים. הבדיקה תחזור בסריקה המלאה הבאה.</p>
    ${external("השיעורים שלי בפורטל",portal.replace("/login","/courses"))}</article>`;
}
function coverageNote(c) {
  if (!c?.gap) return "";
  if (c.missing_courses && c.missing_courses === c.gap) {
    return (state.missing_links || []).map(link => link.source==="portal" ? portalRegistration(link) : `<p class="course-note">בקישור ${Number(link.position)} מתוך
      ${external("השיעורים שלי בפורטל",portal.replace("/login","/courses"))}
      התקבלה הודעת ״קורס לא נמצא״ ב־Moodle${link.name ? ` עבור <strong>${esc(link.name)}</strong>` : ""}.
      הקישור ייבדק שוב בסריקה המלאה הבאה.</p>`).join("");
  }
  const reason = c.enrolment_links ? `קישורים שהובילו למסך הרשמה ב־Moodle · ${c.enrolment_links}` :
    c.login_links ? `קישורים שדרשו כניסה נוספת ל־Moodle · ${c.login_links}` :
    c.other_links ? `קישורים שהובילו לדף אחר ב־Moodle · ${c.other_links}` :
    `קישורים שעדיין לא אומתו · ${c.gap}`;
  return `<p class="course-note">${reason}. כדאי לבדוק דרך
    <a href="https://students.reidman.co.il/Portals/student/courses" target="_blank" rel="noopener noreferrer">השיעורים שלי בפורטל ↗</a>.</p>`;
}
function courseDirectory() {
  const courses = state.courses || [];
  if (!courses.length) return "";
  const c = state.cloud?.coverage;
  const cards = courses.map((course) => {
    if (!/^[1-9][0-9]{0,9}$/.test(course.id)) return "";
    const url = moodle + "course/view.php?id=" + course.id;
    const items = (course.activities || []).filter(a => /^module-\d+$/.test(a.module)).map(a => {
      const kind = {quiz:"בוחן",scorm:"יחידת לימוד",assign:"מטלה",workshop:"סדנה",lesson:"שיעור"}[a.kind] || "פעילות";
      return `<li><a href="${url}#${a.module}" target="_blank" rel="noopener noreferrer">${esc(a.title)} ↗</a>
        <small>${kind} · ${a.checked ? "נבדק גם דף הבוחן" : "אין מועד בכרטיס הקורס"}</small></li>`;
    }).join("");
    return `<a href="${url}" target="_blank" rel="noopener noreferrer">
      <span><strong>${esc(course.name)}</strong>
      <small>${course.deadlines ? "מועדי הגשה או סגירה שנמצאו · " + course.deadlines : "לא נמצא מועד הגשה בכרטיסים"}
      ${course.undated ? " · פעילויות ללא מועד גלוי " + course.undated : ""}</small></span>
      <span aria-hidden="true">↗</span></a>
      ${items ? `<details><summary>פעילויות ללא מועד (${course.activities.length})</summary><ul class="undated-list">${items}</ul></details>` : ""}`;
  }).join("");
  return `<section class="panel directory"><div class="between"><h2>הקורסים שלי</h2>
    <span class="tag">${courses.length} ב־Moodle${c?.portal_only ? " · " + c.portal_only + " מהפורטל בלבד" : ""}</span></div>
    ${c?.full_checked ? `<small>עודכן ב־${israelTime(c.full_checked)}</small>` : ""}
    ${c?.course_failed ? "<p>הבדיקה האחרונה נכשלה. מוצגת הרשימה הקודמת.</p>" : coverageNote(c)}
    ${c?.undated ? "<p>פעילויות ללא מועד סגירה מפורש ייבדקו שוב לפני הוספה ליומן.</p>" : ""}
    ${c?.preview_failed ? '<small>חלק מדפי הבחנים לא היו זמינים בבדיקה האחרונה.</small>' : ""}
    <div class="list">${cards}</div></section>`;
}
const recordAreas = {
  grades: ["הציונים שלי", "ציונים ופירוט לפי קורס", "grades"],
  messages: ["הודעות אישיות", "הודעות מהפורטל", "messages"],
  documents: ["מסמכים ואישורים", "טפסים זמינים והפקה בפורטל", "ishurim"],
};
function recordPanel() {
  if (!state.cloud?.portal || state.demo) return "";
  return `<section class="panel stack"><h2>המידע האישי שלי</h2>
    <div class="list">${Object.entries(recordAreas).map(([key, [name, description]]) =>
      `<button type="button" data-action="records" data-area="${key}">
      <span><strong>${name}</strong><small>${description}</small></span>
      <span aria-hidden="true">←</span></button>`).join("")}</div>
    <small>הנתונים מופיעים רק בפתיחת המסך. קריאה כאן אינה מפיקה מסמך או שולחת בקשה.</small></section>`;
}
function recordRow(area, item) {
  if (area === "grades") {
    const label = [item.year, item.semester && "סמסטר " + item.semester].filter(Boolean).join(" · ");
    return `<article class="record"><div class="between"><strong>${esc(item.course)}</strong>
      <span class="tag">${esc(item.grade ?? "טרם נקבע ציון")}</span></div>
      <small>${esc(label)}</small>${item.components?.length ? `<details>
        <summary>פירוט מטלות (${item.components.length})</summary>
        <ul>${item.components.map(x => `<li>${esc(x.name)} · ${esc(x.grade ?? "טרם נקבע ציון")}</li>`).join("")}</ul></details>` : ""}</article>`;
  }
  if (area === "messages") return `<details class="record"><summary><strong>${esc(item.title || "ללא נושא")}</strong>
      <small>${israelTime(item.date)}</small></summary>
      <p dir="auto" class="record-text">${esc(item.restricted ? "תוכן הודעת הזדהות זמין בפורטל בלבד." : item.body || "אין תוכן טקסטואלי. אפשר לפתוח את ההודעה בפורטל.")}</p></details>`;
  return `<div class="record"><strong>${esc(item.name)}</strong><small>${esc(item.year)}</small></div>`;
}
async function viewRecords(area) {
  if (!Object.hasOwn(recordAreas, area)) return;
  const [name, , path] = recordAreas[area];
  const session = state;
  const data = await api("records/" + area);
  if (state !== session || location.hash !== "#services" || dialog.open) return;
  const rows = data[area];
  const status = !data.checked ? "עדיין אין מידע זמין מהפורטל." :
    data.status !== "ok" ? "הנתונים אינם עדכניים. מוצג העותק האחרון שנשמר." :
    !rows.length ? "לא נמצאו פריטים להצגה." : "";
  show(`<section class="stack"><h2>${name}</h2>
    ${data.checked ? `<small>עדכון אחרון ב־${israelTime(data.checked)} · ${data.count} פריטים</small>` : ""}
    ${status ? `<p role="status">${status}</p>` : ""}
    ${area === "documents" ? "<p>בחרו את הטופס המתאים במסך האישורים בפורטל כדי להפיק אותו. מסמכי הזדהות נשארים שם.</p>" : ""}
    <div>${rows.map(item => recordRow(area, item)).join("")}</div>
    ${external(area === "documents" ? "מעבר להפקה בפורטל" : "פתיחה בפורטל", "https://students.reidman.co.il/Portals/student/" + path)}
  </section>`);
}
function services() {
  const student = "https://students.reidman.co.il/Portals/student/";
  const groups = [
    [
      "לימודים",
      '<a href="#week">מערכת ומבחנים <span>←</span></a>',
      external("קורסים ב־Moodle", moodle),
      external("מערכת בפורטל", student + "schedule"),
      external("בחינות ומטלות", student + "exams"),
      external("השיעורים שלי", student + "courses"),
      external("ציונים", student + "grades"),
      external("רישום לקורסים", student + "virtual-advisor-list"),
    ],
    [
      "שירות ומינהל",
      '<a href="#drafts">פנייה למכללה <span>←</span></a>',
      '<a href="mobittireidman://" rel="noreferrer">פתיחת אפליקציית רידמן במכשיר <span>↗</span></a>',
      external("כניסה לפורטל הסטודנטים", portal),
      external("טופס שירות לסטודנטים", help),
      external("מסמכים ואישורים", student + "ishurim"),
      external("בקשות וערעורים", student + "forumappeal"),
      external("הודעות", student + "messages"),
    ],
    [
      "קהילה",
      external("אתר המכללה", college),
      external("מועדון רידמן", college + "מועדון-רידמן-סטודנטים"),
      external("מידע על קליניקות", college + "קליניקות-המתמחים-של-רידמן"),
      external("ערוץ וידאו", "https://www.youtube.com/user/reidmancollege"),
      external("אינסטגרם", "https://www.instagram.com/reidmancollege/"),
      external("פייסבוק", "https://www.facebook.com/reidman.college.israel"),
    ],
  ];
  main.innerHTML = `<h1>שירותי המכללה</h1><p>הקישורים נפתחים באתרים הרשמיים. ייתכן שתידרש שם כניסה נוספת.</p>
 ${recordPanel()}
 ${courseDirectory()}
 <div class="grid">${groups.map(([name, ...links]) => `<section class="panel"><h2>${name}</h2><div class="list">${links.join("")}</div></section>`).join("")}</div>
 <section class="panel stack"><h2>דרך מערכות המכללה</h2><p>לתשלומים, הצהרות ועדכון פרטים יש להיכנס לפורטל. משובים, קרן שכר לימוד, שאלות ותשובות ו־WhatsApp זמינים מתפריט האפליקציה. אם Moodle מבקש הזדהות אפשר לנסות להיכנס דרך ״השיעורים שלי״ בפורטל.</p></section>`;
}
function kindsList(auto = false) {
  return '<label>סוג האירוע<select name="kind">' + (auto ? '<option value="auto">לפי כותרת האירוע · דילוג על כותרת לא ברורה</option>' : '') + '<option value="lesson">שיעור</option><option value="exam">מבחן</option><option value="deadline">הגשה</option></select></label>';
}
const israelTime = (stamp) => new Date(stamp * 1000).toLocaleString("he-IL", { timeZone: zone });
function showPortalAlert(c) {
  const alert = $("#portal-alert");
  const status = c?.portal?.status;
  const message = c?.challenge ? "המכללה שלחה קוד. יש לאמת את הכניסה כדי לחדש את הסנכרון." :
    status === "reauth" || c?.retry_login ? "עדכוני הפורטל נעצרו. יש לחדש את הכניסה לרידמן." :
    status === "error" ? "בדיקת הפורטל נכשלה. השרת ינסה שוב בבדיקה הבאה." : "";
  const previous = c?.portal?.last_success;
  const last = previous ? ` העדכון האחרון מהפורטל התקבל ב־${israelTime(previous)}.` :
    c?.coverage?.full_checked ? ` הסריקה המלאה האחרונה הסתיימה ב־${israelTime(c.coverage.full_checked)}.` : "";
  const link = location.hash === "#connect" ? "" : '<a href="#connect">מעבר לחיבורים</a>';
  alert.hidden = !message;
  alert.innerHTML = message ? message + last + " ייתכן ששינויים אחרונים עדיין אינם ביומן." + link : "";
}
function connectionStatus(c) {
  const labels = { waiting: "ממתין לבדיקה", ok: "תקין", review: "נדרשת בדיקה", reauth: "יש לחדש הרשאה", error: "הבדיקה נכשלה", otp: "ממתין לקוד מהמכללה" };
  const coverage = c.coverage || {};
  function line(label, id) {
    const r = c[id];
    const last = r?.checked ? "בדיקה אחרונה ב־" + israelTime(r.checked) : "";
    return `<div class="item"><span><b>${label}</b> · ${r ? labels[r.status] : "טרם חובר"} ${r?.issues ? "(" + r.issues + ")" : ""}<br><small>${last}</small></span>
    ${r && !["worker","courses"].includes(id) ? `<button data-action="unlink" data-name="${id}" class="plain">ניתוק</button>` : ""}</div>`;
  }
  const until = c.challenge_until ? new Date(c.challenge_until * 1000).toLocaleTimeString("he-IL", { timeZone: zone }) : "";
  return `${c.challenge ? `<form id="portal-code" class="stack"><label>קוד חד־פעמי שנשלח מהמכללה<input type="password" dir="ltr" inputmode="numeric" autocomplete="one-time-code" name="code" pattern="[0-9]{6}" maxlength="6" required></label><small>השרת ממתין עד ${until} לפי שעון ישראל. הקוד אינו נשמר.</small><button>אימות בפורטל</button></form>` :
    c.retry_login ? '<button data-action="portal-retry">ניסיון כניסה מחדש לפורטל</button>' : ""}
  ${line("שרת", "worker")}${line("Google Calendar", "google")}${line("מנוי יומן Moodle", "moodle")}
  ${line("פורטל הסטודנטים", "portal")}${line("פעילויות בקורסי Moodle דרך הפורטל", "courses")}
  ${c.portal?.last_success ? `<small>עדכון מוצלח אחרון מהפורטל ב־${israelTime(c.portal.last_success)}</small>` : ""}
  ${c.portal?.next_check ? `<small>בדיקת הפורטל הבאה מתוכננת ל־${israelTime(c.portal.next_check)}</small>` : ""}
  ${coverage.full_checked ? `<p>בבדיקה המלאה ב־${new Date(coverage.full_checked*1000).toLocaleString("he-IL",{timeZone:zone})} נמצאו ${coverage.full_lessons} שיעורים ב־${coverage.full_weeks} שבועות. נבדקו ${coverage.courses} קורסי Moodle ונמצאו ${coverage.deadlines} מועדי סגירה או הגשה.</p>` : ""}
  ${coverage.undated ? `<small>${coverage.undated} פעילויות ללא מועד לא נוספו ליומן. <a href="#services">לפירוט לפי קורס</a></small>` : ""}
  ${coverage.quiz_checked ? `<small>דפי בחנים שנבדקו · ${coverage.quiz_checked} · מועדים נוספים שנמצאו בהם · ${coverage.recovered_dates || 0}</small>` : ""}
  ${coverageNote(coverage)}`;
}
function connections() {
  const c = state.cloud;
  if (!c) return "";
  return `<section class="panel stack"><h2>סנכרון בענן</h2>
  <p>בדיקת הפורטל מתוכננת כל 20 דקות. בדיקה ידנית מוצלחת מתחילה את הספירה מחדש. פתיחת הלוח השמור אינה משנה את התזמון. Google Calendar ומנוי Moodle נבדקים כל 30 דקות. שינוי מאומת נשלח ל־Google באותו סבב.</p>
  <div class="stack" id="connection-status" aria-live="polite">${connectionStatus(c)}</div>
  <p>נתוני האפליקציה במכשיר אינם נקראים ישירות. אין צורך להעתיק שוב ליומן שיעורים שכבר מסונכרנים מהפורטל.</p>
  <p>אירועים שמסונכרנים ליומן Google מקבלים את ברירת המחדל של היומן. מי שיש לו הרשאה לצפות בפרטי האירועים ביומן יוכל לראות גם את פרטי הלימודים.</p>
  ${c.setup_client ? `<details><summary>הגדרה ראשונית של לקוח Google</summary>
  <form id="client-setup" class="stack"><p>רק עבור לקוח היישום שהוגדר מראש בשרת. אין להזין סיסמת Google.</p>
  <small dir="ltr">${esc(c.setup_client)}</small><label>Client secret של היישום<input type="password" name="client_secret" dir="ltr" autocomplete="off" required minlength="20" maxlength="200"></label>
  <button>שמירה מוצפנת של הגדרות הלקוח</button></form></details>` : ""}
  <div class="actions">${c.client ? '<button data-action="google">חיבור חשבון Google</button>' : '<small>נדרשת הגדרת לקוח Google בשרת</small>'}
  <button class="secondary" data-action="check">בדיקה עכשיו</button></div>
  <details><summary>חיבור מנוי יומן מ־Moodle</summary><form id="feed" class="stack">
  <p>במנוי לאירועים מסוגים שונים בחרו זיהוי לפי הכותרת. הקישור האישי יישמר מוצפן וישמש לעדכונים אוטומטיים. קורסים ללא אירוע בלוח לא יופיעו כאן.</p>
  <label>קישור לייצוא לוח השנה<input type="password" dir="ltr" autocomplete="off" name="url" maxlength="2048" required></label>
  ${kindsList(true)}<button>שמירה והפעלת סנכרון</button></form></details></section>`;
}
const scopes = { all: "כל הלוח", lesson: "שיעורים בלבד", exam: "מבחנים בלבד", deadline: "הגשות בלבד",
  changes:"שינויים וביטולים בלוח", courses:"קורסים ופעילויות ללא מועד",
  tickets:"מצב פניות ומספר עדכונים", health:"תקינות החיבורים וזמני הסנכרון",
  grades:"ציונים אישיים", messages:"הודעות אישיות ותוכנן", documents:"קטלוג מסמכים ואישורים" };
function agentSettings() {
  return `<section class="panel stack"><h2>סוכנים אישיים</h2>
    <p>כל הרשאה מאפשרת קריאה של תחום אחד מהמידע שנשמר בסנכרון האחרון. הרשאות לוח כוללות שמות ומועדים. הרשאת קורסים כוללת שמות קורסים ופעילויות. המיקום, תוכן הפניות ופרטי הכניסה נשארים חסויים.</p>
    <small>גישה לציונים, לתוכן הודעות אישיות או לרשימת הטפסים מחייבת הרשאה נפרדת לכל תחום. פרטי הזדהות אינם משותפים.</small>
    <form id="grant" class="stack"><label>שם הסוכן<input name="label" maxlength="40" required autocomplete="off"></label>
    <label>מה הסוכן יוכל לקרוא<select name="category">${Object.entries(scopes).map(([key, label]) =>
        `<option value="${key}">${label}</option>`).join("")}</select></label>
    <label>תוקף ההרשאה<select name="minutes"><option value="15">רבע שעה</option>
      <option value="60" selected>שעה</option><option value="1440">יממה</option></select></label>
    <button>יצירת הרשאה לקריאה</button></form>
    <div class="list">${state.grants.map((g) => `<div class="item"><span><b>${esc(g.label || g.id.slice(0, 6))}</b> · ${scopes[g.category]}<br>
      <small>${g.renewable ? (g.expires*1000 > Date.now() ? "חידוש אוטומטי · המפתח הנוכחי בתוקף עד " : "חידוש אוטומטי מתעכב · תוקף המפתח פג ב־") : "עד "}${israelTime(g.expires)}</small></span>
      <button type="button" class="plain" data-revoke="${g.id}">${g.renewable ? "ביטול גישה וחידוש" : "ביטול"}</button></div>`).join("") || "אין הרשאות פעילות"}</div></section>`;
}
function connect() {
  main.innerHTML = `<h1>חיבורים</h1><p>${calendarNotice()} ההזדהות למכללה מתבצעת באתרים הרשמיים.</p>
 ${connections()}<div class="layout"><section class="panel stack"><h2>ייבוא קובץ יומן</h2>
 ${
   state.demo
     ? "<p>ייבוא קבצים זמין רק בחשבון עם הזמנה, כדי שלא ייכנס מידע אישי להדגמה.</p>"
     : `<form class="stack" id="import">
 <p>בחרו קובץ ICS מסוג אחד בלבד. האירועים יישמרו אחרי בדיקת התצוגה המקדימה ואישור.</p>
 <label>מקור<select name="source"><option value="moodle">Moodle</option><option value="portal">פורטל</option><option value="app">אפליקציה</option></select></label>
 ${kindsList()}<label>קובץ ICS<input name="file" type="file" required accept=".ics,text/calendar"></label>
 <small>הקובץ יישלח לשרת לפענוח. בסביבת פיתוח משתמשים רק בקבצי הדגמה.</small>
 <button>תצוגה מקדימה</button></form>`
 }
 </section>${agentSettings()}</div>`;
}
function updateBadge() {
  const count = (state?.alerts || []).filter(a => a.unread).length;
  $("#unread").hidden = !count;
  $("#unread").textContent = count;
}
function alertRow(a) {
  const names = {portal:"פורטל", moodle:"Moodle", google:"יומן Google", courses:"קורסי Moodle", inbox:"פניות"};
  const action = {create:"נוסף ללוח", update:"עודכן בלוח", cancel:"בוטל", restore:"הוחזר ללוח",
    otp:"נדרש קוד חד־פעמי", reauth:"נדרשת התחברות מחדש", review:"יש פרטים שדורשים בדיקה",
    error:"הסנכרון נכשל", restored:"הסנכרון חזר לפעול", reply:"נקלט עדכון חדש לפנייה"};
  const target = {calendar:["week","ללוח"], courses:["services","לבדיקת הקורסים"], inbox:["drafts","לפניות"]};
  const [href, label] = target[a.source] || ["connect","לחיבורים"];
  const interval = (start, end) => `<bdi>${esc(start.slice(0,10))} · ${esc(time(start))}–${esc(time(end))}</bdi>`;
  return `<li class="${a.unread ? "fresh" : ""}">
    <small>${a.unread ? '<span class="tag">חדש</span> ' : ""}${israelTime(a.seen)}</small>
    <strong>${names[a.source] || kinds[a.kind]} · ${action[a.action]}</strong>
    ${a.start ? `<div>${esc(a.title)} · ${interval(a.start,a.end)}</div>
      ${a.old_start && (a.old_start !== a.start || a.old_end !== a.end) ? `<small>קודם לכן ${interval(a.old_start,a.old_end)}</small>` : ""}
      ${a.moved ? "<small>המיקום השתנה</small>" : ""}${a.renamed ? "<small>השם השתנה</small>" : ""}` : ""}
    <a href="#${href}">${label} ←</a></li>`;
}
function alerts() {
  const items = state.alerts || [];
  main.innerHTML = `<h1>התראות</h1><div class="layout"><section class="panel">
    <div class="between"><h2>עדכונים אחרונים</h2>
    ${items.some(a=>a.unread) ? `<button class="plain" data-action="read" data-through="${items[0].seq}">סימון הכול כנקרא</button>` : ""}</div>
    ${items.length ? `<ol class="changes">${items.map(alertRow).join("")}</ol>` :
    "<p>אין התראות כרגע. כאן יופיעו שינויים בלוח, עדכונים לפניות ותקלות בחיבורים.</p>"}</section>
    ${state.cloud ? `<section class="panel stack"><h2>התראות במכשיר</h2>
    <p>אפשר לקבל התראה גם כשהאתר סגור. במסך הנעילה תופיע הודעה כללית. פרטי העדכון זמינים רק אחרי כניסה לחשבון.</p>
    <div id="devices" class="stack" aria-live="polite">בודק את המכשיר…</div></section>` : ""}</div>`;
  if (state.cloud) devicePanel($("#devices")).catch(() => {
    if ($("#devices")) $("#devices").textContent = "בדיקת המכשיר נכשלה. נסו לרענן את הדף.";
  });
}
async function currentSubscription() {
  return (await navigator.serviceWorker?.getRegistration("/"))?.pushManager?.getSubscription();
}
const receiptStore = "companion-delivery-v1";
async function lastDelivery(id) {
  try {
    const stored = await caches.match("/last-push", {cacheName:receiptStore});
    if (!stored) return "";
    const record = await stored.json();
    if (record.id !== id || !Number.isSafeInteger(record.at)) return "";
    const windowState = record.closed === true ? " · האתר היה סגור" : "";
    const status = record.listed ? "נמצאה ברשימת ההתראות של הדפדפן" : "הדפדפן אישר את הצגת ההתראה";
    const when = new Date(record.at).toLocaleString("he-IL", {timeZone:zone});
    return `<small id="last-delivery">${status} · ${when}${windowState}</small>`;
  } catch { return ""; }
}
async function devicePanel(panel) {
  const {devices} = await api("alerts/devices");
  const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const subscription = supported && await currentSubscription();
  const id = subscription && Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",
    new TextEncoder().encode(subscription.endpoint))), v => v.toString(16).padStart(2,"0")).join("");
  const active = devices.some(d=>d.id===id);
  if (active) {
    const worker = await navigator.serviceWorker.getRegistration("/");
    if (worker?.update) worker.update().catch(()=>{});
  }
  panel.innerHTML = `<strong>מכשירים רשומים · ${devices.length} מתוך 5</strong>
    ${active ? await lastDelivery(id) : ""}
    ${devices.some(d=>d.delayed) ? "<small>יש עיכוב במסירה לאחד המכשירים. השרת ינסה שוב.</small>" : ""}
    ${!supported ? "<small>הדפדפן הזה אינו תומך בהתראות. באייפון יש להוסיף את האתר למסך הבית ולפתוח אותו משם.</small>" :
      active ? '<button data-action="push-off" class="secondary">כיבוי במכשיר הזה</button>' :
      Notification.permission === "denied" ? "<small>יש לאפשר התראות בהגדרות האתר בדפדפן.</small>" :
      devices.length < 5 ? '<button data-action="push-on">הפעלת התראות במכשיר הזה</button>' : ""}
    ${devices.length ? '<button class="plain" data-action="push-clear">כיבוי בכל המכשירים</button>' : ""}`;
}
async function enablePush() {
  if (await Notification.requestPermission() !== "granted") return notify("ההתראות במכשיר לא הופעלו.");
  const {key} = await api("alerts/key", {});
  const applicationServerKey = Uint8Array.from(atob(key.replaceAll("-", "+").replaceAll("_", "/")), c=>c.charCodeAt(0));
  await navigator.serviceWorker.register("/sw.js");
  const manager = (await navigator.serviceWorker.ready).pushManager;
  const old = await manager.getSubscription();
  if (old && String(new Uint8Array(old.options.applicationServerKey)) !== String(applicationServerKey))
    await old.unsubscribe();
  const sub = await manager.getSubscription() || await manager.subscribe({userVisibleOnly:true, applicationServerKey});
  try {
    await api("alerts/device", {endpoint:sub.endpoint});
  } catch (error) {
    await sub.unsubscribe();
    throw error;
  }
  alerts();
  notify("המכשיר נרשם לקבלת עדכונים חדשים");
}
function render() {
  updateBadge();
  showPortalAlert(state?.cloud);
  $("nav").hidden = $("#exit").hidden = !state;
  $("#mode").textContent = !state ? "מיזם סטודנטיאלי עצמאי" : state.demo ? "מצב הדגמה" : "חשבון ניסוי";
  if (!state) {
    welcome();
    return;
  }
  const page = location.hash.slice(1);
  const views = { drafts: draftPanel, services, connect, week, alerts };
  const active = Object.hasOwn(views, page) ? page : "week";
  document.querySelectorAll("nav a").forEach((a) => {
    if (a.hash === "#" + active) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  views[active]();
}
let pending = null;
dialog.addEventListener("close", () => {
  pending = null;
});
function localTime(day, clock) {
  const wall = day + "T" + clock + ":00",
    instant = Date.parse(wall + "Z");
  const matches = [2, 3]
    .map((offset) => new Date(instant - offset * 3600000))
    .filter(
      (d) =>
        new Intl.DateTimeFormat("sv-SE", { timeZone: zone, dateStyle: "short", timeStyle: "medium" })
          .format(d)
          .replace(" ", "T") === wall,
    );
  if (matches.length !== 1) throw { status: 422 };
  return matches[0].toISOString();
}
async function handleButton(b) {
  const d = b.dataset;
  if (d.action === "records") return viewRecords(d.area);
  if (d.day) {
    selected = d.day;
    week();
    return;
  }
  if (d.draft) {
    draftPanel(d.draft);
    return;
  }
  if (d.revoke) {
    await api("grants/" + d.revoke, {}, "DELETE");
    await refresh();
    notify("ההרשאה בוטלה");
    return;
  }
  if (d.remove) {
    if (confirm("למחוק את הפנייה והמעקב האישי מכאן? הפנייה במכללה לא תושפע.")) {
      await api("drafts/" + d.remove, {}, "DELETE");
      await refresh();
    }
    return;
  }
  if (d.event) {
    const e = state.events.find((e) => e.id === d.event);
    show(`<div class="stack"><h2>${esc(e.title)}</h2><p>${dateLabel(selected)} · <bdi>${time(e.start)} – ${time(e.end)}</bdi></p>
   <p>${esc(e.location)} · מקור ${sources[e.source]}</p>${calendarAction(e)}
   ${state.cloud && state.calendar_links[e.id] ? "<small>ביטול דורש עדכון מפורש במקור.</small>" : `<button data-cancel="${e.id}" class="secondary danger">הסרה מהלוח שלי בלבד</button>`}</div>`);
    return;
  }
  if (d.cancel) {
    if (confirm("להסיר מהלוח המקומי? השינוי לא ישפיע על המכללה או על קובץ שכבר ייצאת.")) {
      await api("events/" + d.cancel + "/cancel", {});
      dialog.close();
      await refresh();
    }
    return;
  }
  switch (d.action) {
    case "read":
      await api("alerts/read", {through:Number(d.through)});
      return refresh();
    case "push-on":
      return enablePush();
    case "push-off": {
      const sub = await currentSubscription();
      if (sub) {
        await api("alerts/remove",{endpoint:sub.endpoint});
        await sub.unsubscribe();
        await window.caches?.delete(receiptStore);
      }
      return alerts();
    }
    case "push-clear":
      if (confirm("לכבות התראות במכשיר הזה ובכל שאר המכשירים בחשבון?")) {
        await api("alerts/devices",null,"DELETE");
        await (await currentSubscription())?.unsubscribe();
        await window.caches?.delete(receiptStore);
        alerts();
      }
      return;
    case "email-preview": {
      const form = $("#record-reply"), file = $("#email-file").files[0];
      if (!file?.name.toLowerCase().endsWith(".eml") || file.size > 375000) return notify("יש לבחור קובץ EML עד 375 ק״ב.");
      if (form.elements.body.value && !confirm("להחליף את הטקסט שהוקלד בתשובה מהקובץ?")) return;
      try {
        const content = await fileContent(file);
        const email = await api("drafts/" + form.dataset.id + "/email-preview", {content});
        if (form === $("#record-reply") && $("#email-file").files[0] === file)
          replyForm(state.drafts.find(row=>row.id===form.dataset.id), email);
      } catch (e) {
        if (e.status !== 422) throw e;
        notify("לא זוהה מייל מתאים מרידמן עם אסמכתה יחידה. אפשר לתעד את התשובה ידנית.");
      }
      break;
    }
    case "record-reply": {
      const item = state.drafts.find(row=>row.id === $("#draft").dataset.id);
      if (item) replyForm(item);
      break;
    }
    case "prepare-ticket": {
      const id = $("#draft").dataset.id;
      const current = $("#draft");
      b.textContent = "בודק את הטופס…";
      try {
        const result = await api("drafts/" + id + "/prepare", {});
        if (current === $("#draft") && !b.hidden) previewForm(id, result);
      } catch (e) {
        if (e.status === 401) throw e;
        notify("לא ניתן להכין את הטופס כרגע. הטיוטה נשמרה ואפשר לפתוח את הטופס הרשמי.");
      } finally {
        b.textContent = "בדיקה לפני שליחה";
      }
      break;
    }
    case "portal-retry":
      await api("calendar/portal/retry", {});
      notify("נשלחה בקשת כניסה לפורטל. אם יידרש קוד, יופיע כאן שדה אימות.");
      b.hidden = true;
      break;
    case "access":
      await api("access", {});
      await refresh();
      break;
    case "google":
      location.assign((await api("calendar/google/start", {})).url);
      break;
    case "unlink":
      if (confirm("להפסיק את החיבור ולמחוק את ההרשאה השמורה בשרת? האירועים יישארו ביומן.")) {
        await api("calendar/link/" + d.name, null, "DELETE");
        await refresh();
      }
      break;
    case "portal-check":
    case "check": {
      const result = await api("calendar/check" + (d.action === "portal-check" ? "?portal_only=true" : ""), {});
      lastStatusCheck = 0;
      notify(result.queued ? "הבקשה נשלחה. זמני הבדיקות יתעדכנו בסיום." : "הבדיקה כבר מתבצעת.");
      break;
    }
    case "demo":
      await api("demo", {});
      selected = today();
      await refresh();
      break;
    case "new":
      draftPanel();
      break;
    case "copy": {
      const form = $("#draft").elements;
      const label = [state.topics[form.category.value][0], form.sub.value].filter(Boolean).join(" · ");
      await navigator.clipboard.writeText(label + "\n" + form.subject.value + "\n\n" + form.body.value);
      notify("הנוסח הועתק. השליחה נעשית באתר המכללה.");
      break;
    }
    case "untrack": {
      const id = $("#tracking").dataset.id;
      if (!confirm("למחוק את האסמכתה ואת כל התשובות השמורות במעקב האישי?")) break;
      await api("drafts/" + id + "/tracking", null, "DELETE");
      state = await api("home");
      draftPanel(id);
      break;
    }
    case "add":
      show(`<form id="add" class="stack"><h2>אירוע בלוח האישי</h2>
   ${kindsList()}<label>שם<input required name="title" maxlength="120"></label><label>מיקום<input name="location" maxlength="120"></label>
   <label>תאריך בישראל<input name="day" type="date" required value="${selected}"></label>
   <div class="actions"><label>התחלה<input name="start" type="time" required value="09:00"></label><label>סיום<input name="end" type="time" required value="10:30"></label></div>
   <button>שמירה בלוח</button></form>`);
      break;
    case "commit":
      await api("import", pending);
      dialog.close();
      location.hash = "#week";
      await refresh();
      notify("הלוח עודכן. אירועים שסומנו לבדיקה לא יובאו.");
      break;
  }
}
document.addEventListener("click", async (ev) => {
  const b = ev.target.closest(
    "button[data-action],button[data-event],button[data-day],button[data-draft],button[data-cancel],button[data-revoke],button[data-remove]",
  );
  if (!b) return;
  b.disabled = true;
  try {
    await handleButton(b);
  } catch (err) {
    failed(err);
  } finally {
    b.disabled = false;
  }
});
document.addEventListener("change", async (ev) => {
  const field = ev.target;
  if (field.id !== "invite-file") return;
  const input = field.form.elements.namedItem("code");
  input.value = "";
  try {
    const file = field.files[0];
    if (!file || file.size > 110) throw new Error();
    const code = (await file.text()).trim();
    if (!/^[a-zA-Z0-9_-]{32,100}$/.test(code)) throw new Error();
    input.value = code;
  } catch {
    notify("נדרש קובץ טקסט קטן עם קוד הזמנה לעלה בלבד.");
  } finally {
    field.value = "";
  }
});
function fileContent(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = reject;
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.readAsDataURL(file);
  });
}
document.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.target,
    values = Object.fromEntries(new FormData(form));
  const button = ev.submitter || form.querySelector("button:not([type=button])");
  button.disabled = true;
  try {
    switch (form.id) {
      case "record-reply": {
        const id = form.dataset.id;
        try {
          await api("drafts/" + id + "/reply", {...values, reference:form.dataset.ref});
        } catch (e) {
          if (e.status === 422) return notify("יש להזין תשובה ולוודא שמספר הפנייה שמופיע בה תואם לאסמכתה השמורה.");
          if (e.status === 409) return notify("יש להמתין לסיום השליחה ולבדוק שהאסמכתה לא השתנתה.");
          throw e;
        }
        if (form === $("#record-reply")) dialog.close();
        state = await api("home");
        if (location.hash === "#drafts" && $("#draft")?.dataset.id === id) draftPanel(id);
        notify("התשובה נשמרה במעקב האישי.");
        break;
      }
      case "send-ticket": {
        const id = form.dataset.id;
        const extras = {};
        for (const k of Object.keys(values)) if (k.startsWith("extra_")) {
          extras[k.slice(6)] = values[k];
          delete values[k];
        }
        if (values.consent !== "on" || !form.proof) break;
        const file = values.document;
        if (file?.name) {
          if (values.approveFile !== "on") return;
          const content = await fileContent(file);
          if (form !== $("#send-ticket") || !form.elements.consent.checked ||
              !form.elements.approveFile.checked || form.elements.document.files[0] !== file) return;
          values.attachment = {extension:file.name.split(".").pop().toLowerCase(), content, confirmed:true};
        }
        delete values.document;
        delete values.approveFile;
        button.textContent = "ממתינים לתשובת המכללה…";
        try {
          await api("drafts/" + id + "/send", {...values, proof:form.proof, confirm:true, consent:true, extras});
        } catch (e) {
          if (e.status === 401) throw e;
          if ([413, 422, 429].includes(e.status)) {
            button.textContent = "אישור ושליחה למכללה";
            notify(e.status === 429 ? "הטופס בשימוש כרגע. נסו שוב בעוד רגע." : "בדקו את סוג הקובץ וגודלו, את השדות ואת כתובת המייל של החשבון המחובר.");
            return;
          }
        }
        form.reset();
        if (form === $("#send-ticket")) dialog.close();
        if (!state) break;
        state = await api("home");
        if (location.hash === "#drafts") draftPanel(id);
        const item = state.drafts.find(row=>row.id===id);
        notify(item?.delivery === "submitted" ? "התקבלה אסמכתה מהמכללה." :
          item?.delivery ? "יש לבדוק את מצב השליחה לפני פעולה נוספת." : "לא התקבל אישור. בדקו את הטיוטה ואת הטופס הרשמי.");
        break;
      }
      case "portal-code":
        await api("calendar/portal/code", values);
        form.reset();
        notify("הקוד נשלח לבדיקה בפורטל.");
        form.hidden = true;
        break;
      case "client-setup":
        await api("calendar/google/setup", values);
        form.reset();
        await refresh();
        break;
      case "feed":
        await api("calendar/moodle", values);
        form.reset();
        await refresh();
        break;
      case "login":
        await api("login", values);
        await refresh();
        break;
      case "add": {
        const { day, start, end, ...other } = values;
        await api("events", { ...other, start: localTime(day, start), end: localTime(day, end) });
        selected = day;
        dialog.close();
        await refresh();
        break;
      }
      case "grant": {
        const result = await api("grants", { ...values, minutes: Number(values.minutes) });
        await refresh();
        show(`<div class="stack"><h2>הרשאה לקריאה · ${scopes[values.category]}</h2>
         <p>תוקף ההרשאה בדקות · ${Number(values.minutes)}</p>
         <code dir="ltr">GET ${esc(result.endpoint)}<br>Authorization: Bearer …</code>
         <p>הקוד יוצג פעם אחת. יש להעביר אותו ישירות למאגר הסודות של הסוכן.</p>
         <input aria-label="קוד גישה חד־פעמי להצגה" readonly dir="ltr" value="${esc(result.token)}"></div>`);
        break;
      }
      case "tracking": {
        const id = form.dataset.id;
        await api("drafts/" + id + "/tracking", values);
        state = await api("home");
        draftPanel(id);
        notify("המעקב האישי עודכן.");
        break;
      }
      case "draft": {
        if (values.sub) values.category += ":" + values.sub;
        delete values.sub;
        const saved = await api("drafts" + (form.dataset.id ? "?draft_id=" + form.dataset.id : ""), values);
        state = await api("home");
        draftPanel(saved.id);
        notify("הטיוטה נשמרה. היא לא נשלחה למכללה.");
        break;
      }
      case "import": {
        const { file, ...params } = values;
        if (file.size > 400000) throw { status: 413 };
        const data = { ...params, content: await file.text() };
        const preview = await api("import", data);
        pending = { ...data, preview_key: preview.preview_key };
        const labels = {
          create: "הוספה",
          update: "עדכון",
          review: "לבדיקה · לא ייובא",
          unchanged: "ללא שינוי",
        };
        show(`<div class="stack"><h2>בדיקת הייבוא</h2><small>אירועים שלא ניתן לקרוא · ${preview.skipped}</small>
 <div class="preview">${preview.changes.map((e) => `<p>${labels[e.action]} · ${esc(e.title)} · <bdi>${e.start.slice(0, 16)}</bdi> ${e.status === "cancelled" ? "· ביטול" : ""}</p>`).join("") || "לא נמצאו אירועים נתמכים"}</div>
 ${preview.changes.some((e) => ["create", "update"].includes(e.action)) ? '<button data-action="commit">אישור הוספות ועדכונים</button>' : ""}</div>`);
        break;
      }
    }
  } catch (err) {
    failed(err);
  } finally {
    button.disabled = false;
  }
});
$("#exit").onclick = async () => {
  try {
    await api("logout", {});
    state = null;
    location.hash = "";
    render();
  } catch (err) {
    failed(err);
  }
};
let checkingStatus = false, lastStatusCheck = 0;
setInterval(async () => {
  const panel = $("#connection-status");
  if (!state?.cloud || document.hidden || checkingStatus) return;
  if (!panel && Date.now() - lastStatusCheck < 30000) return;
  const current = state;
  checkingStatus = true;
  lastStatusCheck = Date.now();
  try {
    const next = await api("calendar/status");
    if (current !== state || panel !== $("#connection-status") || !next) return;
    if (next.challenge && state.cloud.challenge && next.challenge_until === state.cloud.challenge_until) return;
    if (JSON.stringify(state.cloud) !== JSON.stringify(next)) {
      if (next.worker?.checked !== current.cloud.worker?.checked || next.latest_alert !== current.cloud.latest_alert) {
        const updated = await api("home");
        if (current !== state || panel !== $("#connection-status")) return;
        state = updated;
        updateBadge();
        if (location.hash === "#alerts" && !dialog.open) alerts();
        if ($(".weekbar") && !dialog.open) week();
        if (location.hash === "#services" && !dialog.open) services();
        const selectedTicket = $("#draft")?.dataset.id;
        if (selectedTicket && $("#tracking-panel") && !$("#tracking-panel").hidden &&
            !$("#tracking")?.dataset.dirty && !dialog.open &&
            updated.drafts.some(d=>d.id===selectedTicket && d.state)) draftPanel(selectedTicket);
      } else {
        state.cloud = next;
      }
      showPortalAlert(next);
      if (panel) panel.innerHTML = connectionStatus(next);
    }
  } catch (err) {
    if (err.status === 401) failed(err);
  } finally {
    checkingStatus = false;
  }
}, 5000);
window.addEventListener("hashchange", () => {
  dialog.close();
  render();
  main.focus();
});
(async () => {
  try {
    const health = await api("health");
    canDemo = health.demo;
    canAccess = health.access;
    if (location.search === "?consent=failed") {
      history.replaceState(null, "", "/#connect");
      notify("חיבור Google נכשל. יש לבחור בחשבון המתאים ולאשר גישה ליומן.");
    }
    await refresh();
  } catch (err) {
    render();
    if (err.status !== 401) failed(err);
  }
})();
