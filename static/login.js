"use strict";
try {
  const saved = JSON.parse(localStorage.getItem("gpt-local.preferences.v1") || "null");
  if (saved && (saved.theme === "light" || saved.theme === "dark")) {
    document.documentElement.dataset.theme = saved.theme;
  }
  const size = Number(saved?.fontSize);
  if (Number.isFinite(size)) {
    const clamped = Math.min(22, Math.max(12, Math.round(size)));
    document.documentElement.style.setProperty("--font-size", clamped + "px");
  }
} catch { /* Default theme from stylesheet. */ }
// The Strict cookie can accompany a same-origin fetch once the login document loads.
fetch("/api/runtime", { credentials: "same-origin" })
  .then(response => {
    if (response.ok) location.replace("/");
  })
  .catch(() => { /* Leave the login form available. */ });

if (new URLSearchParams(location.search).get("changed") === "1") {
  const notice = document.createElement("p");
  notice.setAttribute("role", "status");
  notice.textContent = "비밀번호가 변경되었습니다. 다시 로그인하세요.";
  document.getElementById("login").prepend(notice);
}
document.getElementById("login").onsubmit = async event => {
  event.preventDefault();
  const error = document.getElementById("error");
  error.textContent = "";
  const input = document.getElementById("password"), password = input.value;
  input.value = "";
  try {
    const response = await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json", "X-GPT-Request": "1" }, body: JSON.stringify({ password }) });
    const result = await response.json();
    if (!response.ok) throw Error(result.error);
    location.replace("/");
  } catch (e) {
    error.textContent = e.message || "로그인에 실패했습니다.";
    input.focus();
  }
};
