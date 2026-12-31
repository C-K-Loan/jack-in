(function(){
  const $=id=>document.getElementById(id),esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  let timer=0,data=null,note="";
  const css=document.createElement("style");
  css.textContent="#kb-cols{display:flex;gap:8px;overflow-x:auto;align-items:flex-start}.kb-col{min-width:200px;flex:1;background:var(--bg2,#1b1b1b);border-radius:6px;padding:6px}.kb-col.over{outline:2px dashed var(--acc)}.kb-col h4{margin:0 0 6px}.kb-card{background:var(--bg,#111);border:1px solid #444;border-radius:5px;padding:6px;margin-bottom:6px;font-size:13px}.kb-card[draggable=true]{cursor:grab}.kb-auto{color:var(--acc);font-size:11px}";
  document.head.appendChild(css);
  function render(){
    if(!data)return;
    $("kb-msg").textContent=note||data.total+" tasks"+(data.can_move?" - drag a card to change its status":" - view only on this device");
    $("kb-cols").innerHTML=data.columns.map(c=>`<div class="kb-col" data-col="${c.key}"><h4>${esc(c.title)} <span class="sub">${c.cards.length}</span></h4>`+c.cards.map(k=>`<div class="kb-card" data-id="${esc(k.id)}" draggable="${data.can_move}"><b>${esc(k.id)}</b> ${esc(k.title)}<div class="sub">${esc(k.assigned||"unassigned")} - ${esc(k.priority)}</div>${k.auto?`<div class="kb-auto">auto: ${esc(k.auto)}</div>`:""}${k.pr_unavailable?`<div class="sub kb-pr">PR status unavailable</div>`:""}</div>`).join("")+`</div>`).join("");
  }
  async function load(){
    try{const r=await fetch("/api/kanban",{cache:"no-store"});data=await r.json();render()}catch(e){$("kb-msg").textContent="the board could not be loaded"}
  }
  async function move(id,status){
    const r=await fetch("/api/kanban/move",{method:"POST",headers:{"Content-Type":"application/json","X-Dash":DASH_TOKEN},body:JSON.stringify({id,status})});
    const j=await r.json().catch(()=>({}));
    note=r.ok?"":"move refused: "+(j.error||r.status);
    await load();
    const at=r.ok&&data&&data.columns.find(c=>c.cards.some(k=>k.id===id&&k.auto));
    if(at&&at.key!==status){note=`${id} is saved as ${status}, but shown in ${at.title}: ${at.cards.find(k=>k.id===id).auto}`;render()}
  }
  const cols=$("kb-cols");
  cols.addEventListener("dragstart",e=>{const k=e.target.closest(".kb-card");if(k)e.dataTransfer.setData("text/plain",k.dataset.id)});
  cols.addEventListener("dragover",e=>{const c=e.target.closest(".kb-col");if(c){e.preventDefault();c.classList.add("over")}});
  cols.addEventListener("dragleave",e=>{const c=e.target.closest(".kb-col");if(c)c.classList.remove("over")});
  cols.addEventListener("drop",e=>{const c=e.target.closest(".kb-col");if(!c)return;e.preventDefault();c.classList.remove("over");const id=e.dataTransfer.getData("text/plain");if(id&&data&&data.can_move)move(id,c.dataset.col)});
  function tick(){if(!$("kanban").hidden&&!document.hidden)load()}
  // the page shows a panel by its `hidden` attribute, for a click as for a link, a reload or back/forward; this script runs before the first show
  function shown(){clearInterval(timer);if(!$("kanban").hidden){load();timer=setInterval(tick,10000)}}
  new MutationObserver(shown).observe($("kanban"),{attributes:true,attributeFilter:["hidden"]});
  shown();
})();
