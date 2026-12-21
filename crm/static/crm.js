(() => {
  "use strict";
  const dialog = document.querySelector("#crm-dialog");
  let opener = null, dirty = false;
  async function openCard(url) {
    const target = new URL(url, location.origin);
    target.searchParams.set("dialog", "1");
    const response = await fetch(target, {credentials:"same-origin"});
    if (!response.ok || !new URL(response.url).pathname.startsWith("/crm/")) {
      location.assign(response.url); return;
    }
    document.querySelector("#dialog-content").innerHTML = await response.text();
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop=0;
  }
  document.addEventListener("click", async e => {
    if (e.target.closest("[data-print]")) { window.print(); return; }
    if (e.target.closest(".dialog-close")) { dialog.close(); return; }
    const link = e.target.closest("a[data-dialog]");
    if (link && dialog && !e.ctrlKey && !e.metaKey && !e.shiftKey && e.button===0) {
      e.preventDefault(); opener=link;
      try { await openCard(link.href); } catch { location.assign(link.href); }
    }
    const add=e.target.closest(".add-stock-line");
    if (add) {
      const container=add.closest("form").querySelector(".stock-lines");
      const line=container.querySelector(".stock-line").cloneNode(true);
      line.querySelectorAll("input").forEach(i => {i.value=i.name==="qty"?"1":"";});
      line.querySelector("select").replaceChildren(new Option("Выберите товар", ""));
      line.querySelector(".picker-message").textContent="";
      container.append(line);
    }
    const remove=e.target.closest(".remove-stock-line");
    if (remove && remove.closest(".stock-lines").children.length>1) remove.closest(".stock-line").remove();
  });
  dialog?.addEventListener("close", () => { if (dirty) location.reload(); else opener?.focus(); });
  document.addEventListener("submit", async e => {
    const form=e.target;
    if (form.method.toLowerCase()!=="post") return;
    e.preventDefault();
    if(form.dataset.busy)return;
    if (e.submitter?.dataset.confirm && !confirm(e.submitter.dataset.confirm))return;
    form.querySelector(".form-error")?.remove();
    const data=new FormData(form);
    if(e.submitter?.name)data.append(e.submitter.name,e.submitter.value);
    form.dataset.busy="1";
    const buttons=[...form.querySelectorAll("button")]; buttons.forEach(b=>b.disabled=true);
    try {
      const response=await fetch(form.getAttribute("action") || location.href,{method:"POST",body:data,credentials:"same-origin",headers:{Accept:"application/json"}});
      if(!response.ok){
        let message="Не удалось сохранить. Проверьте введённые данные.";
        try {const body=await response.json();if(typeof body.detail==="string")message=body.detail;}catch{}
        throw new Error(message);
      }
      const target=new URL(response.url);
      if(dialog?.open && /^\/crm\/orders\/\d+$/.test(target.pathname)) {
        dirty=true; await openCard(target);
      } else location.assign(target);
    } catch(error) {
      const node=document.createElement("p");node.className="form-error";node.setAttribute("role","alert");node.textContent=error.message || "Ошибка связи. Проверьте результат перед повторной отправкой.";
      form.prepend(node);node.scrollIntoView({block:"nearest"});
    } finally {delete form.dataset.busy;buttons.forEach(b=>b.disabled=false);}
  });
  const timers=new WeakMap(),requests=new WeakMap();
  document.addEventListener("input",e=>{
    if(!e.target.matches("[data-product-search]"))return;
    const input=e.target;
    clearTimeout(timers.get(input));
    requests.get(input)?.abort();
    const controller=new AbortController();requests.set(input,controller);
    timers.set(input,setTimeout(async()=>{
      const picker=input.closest(".product-picker");
      try{
        const response=await fetch("/crm/products/search?q="+encodeURIComponent(input.value),{signal:controller.signal,headers:{Accept:"application/json"}});
        if(!response.ok)throw new Error("Не удалось найти товары");
        const rows=await response.json();
        if(controller.signal.aborted)return;
        const select=picker.querySelector("select");
        const placeholder=new Option(select.required?"Выберите товар":"Новый быстрый товар","");
        select.replaceChildren(placeholder,...rows.map(p=>{const o=new Option([p.brand,p.code,p.name].filter(Boolean).join(" · "),p.id);o.dataset.product=JSON.stringify(p);return o;}));
        select.dispatchEvent(new Event("change",{bubbles:true}));
        picker.querySelector(".picker-message").textContent=rows.length?"Найдено: "+rows.length+(rows.length===30?" · уточните запрос для остальных":""):"Совпадений нет";
      }catch(error){if(error.name!=="AbortError")picker.querySelector(".picker-message").textContent="Не удалось загрузить товары";}
    },220));
  });
  document.addEventListener("change",e=>{
    if(!e.target.matches(".product-picker select"))return;
    const raw=e.target.selectedOptions[0]?.dataset.product;
    const container=e.target.closest(".stock-line")||e.target.closest("form");
    for(const key of ["code","brand","name"]){const input=container.querySelector('[name="'+key+'"]');if(input)input.readOnly=Boolean(raw);}
    if(!raw)return;
    const p=JSON.parse(raw);
    // В старом справочнике 0 заменял пустую закупку. Бесплатный приход подтверждают вручную.
    if(container.matches(".stock-line") && Number(p.cost)===0)p.cost="";
    for(const key of ["code","brand","name","price","cost"]){const input=container.querySelector('[name="'+key+'"]');if(input)input.value=p[key];}
  });
})();
