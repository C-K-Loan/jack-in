/* "by state" view of the agents list (parity gap 4): needs-input / ready-for-review / working / idle, from /api/groups. Opt-in: the #vgrp checkbox; its state is
   localStorage dashGroups ("1" = on) so it survives a reload. Loaded lazily by index.html. Replaces the agents TABLE only (fleets/orgs/tasks views and the cards/tree
   layouts are untouched). Every server string goes in through textContent. */
(()=>{
const KEY="dashGroups",TITLES={"needs-input":"Needs input","ready-for-review":"Ready for review","working":"Working","idle":"Idle"},ORDER=["needs-input","ready-for-review","working","idle"];
const st=document.createElement("style");
st.textContent="body.grp #atab{display:none}#grpv{margin:8px 0}#grpv[hidden]{display:none}#grpv h3{margin:14px 0 4px;font-size:13px;text-transform:uppercase;letter-spacing:.04em}#grpv h3 b{color:var(--mut);font-weight:400}#grpv .gr{display:flex;gap:10px;padding:4px 6px;border-bottom:1px solid var(--line);cursor:pointer}#grpv .gr:hover{background:var(--hov,rgba(128,128,128,.12))}#grpv .gn{flex:none;min-width:180px;font-weight:600}#grpv .gt{color:var(--mut);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#grpv .ge{color:var(--mut);padding:4px 6px}";
document.head.appendChild(st);
const box=document.getElementById("grpv"),chk=document.getElementById("vgrp");let at=0,busy=false,last="";
function paint(j){
  const sig=JSON.stringify(j.groups);if(sig===last)return;last=sig;box.textContent="";
  for(const g of ORDER){const rows=(j.groups||{})[g]||[];
    const h=document.createElement("h3");h.dataset.g=g;h.append(TITLES[g]+" ");const c=document.createElement("b");c.textContent="("+rows.length+")";h.append(c);box.append(h);
    if(!rows.length){const e=document.createElement("div");e.className="ge";e.textContent="none";box.append(e);continue}
    for(const r of rows){const d=document.createElement("div");d.className="gr";d.dataset.n=r.name;
      const n=document.createElement("span");n.className="gn";n.textContent=r.name;
      const t=document.createElement("span");t.className="gt";t.textContent=r.ask||r.task||r.state_text||r.state;
      d.append(n,t);d.onclick=()=>{if(typeof openFullChat==="function")openFullChat(r.name)};box.append(d)}}
}
async function load(){
  if(busy)return;busy=true;at=Date.now();
  try{const r=await fetch("/api/groups",{cache:"no-store"});if(r.ok)paint(await r.json())}catch(e){}
  busy=false}
function sync(){
  const on=chk.checked;try{localStorage.setItem(KEY,on?"1":"0")}catch(e){}
  const show=on&&typeof viewMode!=="undefined"&&viewMode==="agents"&&typeof LAYOUT!=="undefined"&&LAYOUT==="table";
  document.body.classList.toggle("grp",show);box.hidden=!show;
  if(show&&Date.now()-at>8000)load()}
window.__grpSync=()=>{at=0;sync()};
chk.addEventListener("change",window.__grpSync);setInterval(sync,1000);window.__grpSync();
})();
