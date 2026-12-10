"""登入頁的固定資源：樣式表、頁面腳本與 404 說明。

資源是 Python 字串而不是獨立檔案，這樣隨 wheel 一起安裝、不需要額外的 package data 設定。
`AuthServer` 從同一個一次性識別路徑下以 `style.css`、`page.js` 提供它們。
"""

from __future__ import annotations

import json

# 一次性識別失效或路徑不存在時的說明；伺服器的 404 頁與腳本的 404 訊息共用這一句。
NOT_FOUND_MESSAGE = (
    "This sign-in URL has expired or is incorrect. Ask the AI to call login "
    "again to obtain a new local sign-in URL."
)

STYLE_CSS = """\
body { font-family: system-ui, "Noto Sans TC", sans-serif; max-width: 42rem; margin: 2rem auto;
       padding: 0 1rem; line-height: 1.6; color: #222; background: #fafafa; }
h1 { font-size: 1.4rem; }
form { background: #fff; border: 1px solid #ccc; border-radius: 6px; padding: 1rem 1.25rem; }
label.field { display: block; margin: 0.75rem 0 0.25rem; font-weight: 600; }
input[type=text], input[type=password] { width: 100%; box-sizing: border-box; padding: 0.4rem;
       font-size: 1rem; }
fieldset { margin: 1.25rem 0 0; border: 1px solid #ddd; border-radius: 6px; }
.term { margin: 0.6rem 0; }
.term .desc { color: #555; font-size: 0.9rem; margin-left: 1.6rem; }
.term .date { color: #1b6e2a; font-size: 0.9rem; }
button { margin-top: 1rem; padding: 0.5rem 1.5rem; font-size: 1rem; }
button:disabled { cursor: not-allowed; }
.box { border-radius: 6px; padding: 0.6rem 0.9rem; margin: 0.75rem 0; border: 1px solid #ccc;
       background: #fff; }
.box.ok { border-color: #2e8b3d; background: #eef9f0; }
.box.error { border-color: #c0392b; background: #fdf0ee; }
.box.warn { border-color: #b7791f; background: #fff7e6; }
.box.notice { border-color: #2b6cb0; background: #eef5fc; }
.box ul { margin: 0.25rem 0 0; padding-left: 1.25rem; }
.note { color: #555; font-size: 0.9rem; }
"""

# 腳本只在送出的那一刻建立 FormData 並直接交給 fetch：不讀取、不保存、不記錄任何欄位的值。
# 送出之後（無論成功、失敗或逾時）都不改用一般的表單送出，避免密碼被送出第二次。
_PAGE_JS_TEMPLATE = """\
(function () {
  "use strict";

  var NOT_FOUND_MESSAGE = __NOT_FOUND_MESSAGE__;
  var GENERIC_ERROR_MESSAGE =
    "Sign-in did not complete. Refresh this local page and try again.";
  var CLOSE_REFUSED_MESSAGE = "Your browser prevented this tab from closing. You can close it yourself.";
  // window.close() 之後頁面還在的話，就是瀏覽器不允許關閉。
  var CLOSE_CHECK_MS = 500;

  var submitting = false;

  function showError(message) {
    document.body.setAttribute("data-state", "submit-error");
    var box = document.getElementById("submit-error");
    if (!box) {
      box = document.createElement("div");
      box.id = "submit-error";
      box.className = "box error";
      var form = document.getElementById("login-form");
      if (form) {
        form.parentNode.insertBefore(box, form);
      } else {
        document.body.insertBefore(box, document.body.firstChild);
      }
    }
    box.textContent = message;
  }

  function scheduleClose(delayMs) {
    window.setTimeout(function () {
      window.close();
      window.setTimeout(function () {
        var note = document.getElementById("auto-close-note");
        if (note) {
          note.textContent = CLOSE_REFUSED_MESSAGE;
        }
      }, CLOSE_CHECK_MS);
    }, delayMs);
  }

  // 以回應的 <body> 取代目前的 <body>：舊表單連同密碼欄一起消失。
  // DOMParser 解析出來的 <script> 不會執行（伺服器也不放）。
  function present(text) {
    var parsed = new DOMParser().parseFromString(text, "text/html");
    document.title = parsed.title;
    document.documentElement.replaceChild(document.adoptNode(parsed.body), document.body);
    submitting = false;
    var delay = Number(document.body.getAttribute("data-auto-close-ms"));
    if (document.body.getAttribute("data-state") === "login-ok" && delay > 0) {
      scheduleClose(delay);
    }
  }

  function handleResponse(response) {
    if (response.status === 404) {
      showError(NOT_FOUND_MESSAGE);
      return undefined;
    }
    var contentType = (response.headers.get("Content-Type") || "")
      .split(";")[0]
      .trim()
      .toLowerCase();
    if ((response.status === 200 || response.status === 400) && contentType === "text/html") {
      return response.text().then(present);
    }
    showError(GENERIC_ERROR_MESSAGE);
    return undefined;
  }

  // 「補同意條款」以 location.replace 前往，不在歷史紀錄多一筆：從連結開啟的分頁只有一筆
  // 歷史紀錄時，登入成功後 window.close() 才會被瀏覽器接受。帶修飾鍵或中鍵的點擊照瀏覽器
  // 預設（在新分頁開啟）；沒有腳本時它就是一般的連結。
  document.addEventListener("click", function (event) {
    var target = event.target;
    var link = target && target.closest ? target.closest("#relogin") : null;
    if (!link || event.defaultPrevented || event.button !== 0) {
      return;
    }
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
      return;
    }
    event.preventDefault();
    window.location.replace(link.href);
  });

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || form.id !== "login-form") {
      return;
    }
    event.preventDefault();
    if (submitting) {
      return;
    }
    submitting = true;
    document.body.setAttribute("data-state", "submitting");
    var button = form.querySelector("button[type=submit]");
    if (button) {
      button.disabled = true;
      button.textContent = "Signing in…";
    }
    fetch(form.action, {
      method: "POST",
      body: new URLSearchParams(new FormData(form)),
      credentials: "same-origin"
    })
      .then(handleResponse)
      .catch(function () {
        showError(GENERIC_ERROR_MESSAGE);
      });
  });
})();
"""

PAGE_JS = _PAGE_JS_TEMPLATE.replace(
    "__NOT_FOUND_MESSAGE__", json.dumps(NOT_FOUND_MESSAGE, ensure_ascii=False)
)
