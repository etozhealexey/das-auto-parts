// Формы возврата загружаются только после открытия. Обычная ссылка работает без JavaScript.
(function () {
  var dialog = document.getElementById('return-dialog');
  if (!dialog || !dialog.showModal) return;
  var content = dialog.querySelector('[data-return-content]');
  var close = dialog.querySelector('.return-dialog-close');
  var generation = 0, loadingController, submitting = false;
  close.addEventListener('click', function () { if (!submitting) dialog.close(); });
  dialog.addEventListener('cancel', function (event) { if (submitting) event.preventDefault(); });
  dialog.addEventListener('close', function () {
    generation++;
    if (loadingController) loadingController.abort();
  });
  document.addEventListener('click', async function (event) {
    var link = event.target.closest('[data-return-open]');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    var current = ++generation;
    if (loadingController) loadingController.abort();
    loadingController = new AbortController();
    var requestController = loadingController;
    content.textContent = 'Загружаем товары заказа…';
    dialog.showModal();
    var timer = setTimeout(function () { requestController.abort(); }, 15000);
    try {
      var response = await fetch(link.href + '?fragment=1', {credentials:'same-origin', cache:'no-store', signal:requestController.signal});
      if (response.redirected) { window.location.assign(response.url); return; }
      if (!response.ok) throw new Error('Не удалось открыть форму');
      var html = await response.text();
      if (current !== generation) return;
      content.innerHTML = html;
      var first = content.querySelector('input[type="number"]:not([disabled]), textarea, a');
      if (first) first.focus();
    } catch (error) {
      if (current !== generation) return;
      content.textContent = 'Не удалось загрузить форму. ';
      var fallback = document.createElement('a');
      fallback.href = link.href; fallback.className = 'link'; fallback.textContent = 'Открыть отдельной страницей';
      content.appendChild(fallback);
    } finally { clearTimeout(timer); }
  });
  dialog.addEventListener('submit', async function (event) {
    var form = event.target.closest('[data-return-form]');
    if (!form) return;
    event.preventDefault();
    if (submitting) return;
    var button = form.querySelector('[type="submit"]'), error = form.querySelector('.return-form-error');
    submitting = true; close.disabled = true; button.disabled = true; button.textContent = 'Отправляем…';
    error.hidden = true;
    var controller = new AbortController(), timer = setTimeout(function () { controller.abort(); }, 20000);
    try {
      var response = await fetch(form.action, {method:'POST', body:new FormData(form), credentials:'same-origin', headers:{Accept:'application/json'}, signal:controller.signal});
      if (response.redirected) { window.location.assign(response.url); return; }
      var data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось сохранить заявку');
      if (!/^\/returns\/\d+\?created=1$/.test(data.url)) throw new Error('Не удалось получить номер заявки');
      window.location.assign(data.url);
    } catch (failure) {
      error.textContent = failure.name === 'Error' ? failure.message : 'Не удалось получить ответ сервера. Проверьте «Мои заявки на возврат» или повторите отправку этой формы.';
      error.hidden = false;
    } finally {
      clearTimeout(timer); submitting = false; close.disabled = false; button.disabled = false; button.textContent = 'Отправить заявку';
    }
  });
})();
