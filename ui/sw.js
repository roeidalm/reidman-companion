"use strict";
// Never cache account data or display personal content on the lock screen.
const receiptStore = "companion-delivery-v1";
self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
async function displayUpdate() {
  const tag = "student-updates";
  let closed = null;
  try {
    closed = !(await self.clients.matchAll({type:"window",includeUncontrolled:true})).length;
  } catch { /* Window diagnostics must never suppress an alert. */ }
  const at = Date.now();
  await self.registration.showNotification("עלה", {
    body: "יש עדכון חדש בחשבון הלימודים שלך",
    tag, lang: "he", dir: "rtl", data: {at}
  });
  try {
    const sub = await self.registration.pushManager.getSubscription();
    if (!sub) return;
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(sub.endpoint));
    const id = Array.from(new Uint8Array(hash), b=>b.toString(16).padStart(2,"0")).join("");
    let listed = false;
    try {
      const notifications = await self.registration.getNotifications({tag});
      listed = notifications.some(n => n.data?.at === at);
    } catch { /* Some browsers can display notifications but cannot list them. */ }
    // Single local receipt. No content, endpoint, account or browsing data leaves the device.
    const cache = await caches.open(receiptStore);
    await cache.put("/last-push", new Response(JSON.stringify({id,at,closed,listed})));
  } catch { /* Local storage may be unavailable after successful delivery. */ }
}
self.addEventListener("push", event => event.waitUntil(displayUpdate()));
self.addEventListener("notificationclick", event => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow("/#alerts"));
});
