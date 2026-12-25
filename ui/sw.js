"use strict";
// Never cache account data or display personal content on the lock screen.
self.addEventListener("push", event => {
  event.waitUntil(self.registration.showNotification("עלה", {
    body: "יש עדכון חדש בחשבון הלימודים שלך",
    tag: "student-updates", lang: "he", dir: "rtl"
  }));
});
self.addEventListener("notificationclick", event => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow("/#alerts"));
});
