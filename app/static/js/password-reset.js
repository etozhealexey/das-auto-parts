(() => {
  const fields = document.getElementById("reset-fields");
  const input = fields.querySelector('input[name="token"]');
  if (window.location.hash) {
    const params = new URLSearchParams(window.location.hash.slice(1));
    input.value = params.get("token") || "";
    window.history.replaceState(null, "", window.location.pathname);
  }
  const valid = /^[A-Za-z0-9_-]{43}$/.test(input.value);
  fields.hidden = !valid;
  document.getElementById("reset-link-error").hidden = valid;
})();
