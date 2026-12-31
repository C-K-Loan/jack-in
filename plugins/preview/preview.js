(function(){
  const $=id=>document.getElementById(id);
  const SIZES={desktop:[0,0],tablet:[820,1180],phone:[390,844]};
  let size="desktop",open=[];
  function fit(){
    const f=$("pv-frame"),s=SIZES[size];
    f.style.width=s[0]?s[0]+"px":"100%";
    f.style.height=s[1]?s[1]+"px":"70vh";
    document.querySelectorAll("#pv-sizes button").forEach(b=>b.classList.toggle("on",b.dataset.size===size));
  }
  function go(){
    const port=Number($("pv-port").value),path=($("pv-path").value||"/").replace(/^\/*/,"/");
    if(!open.includes(port)){$("pv-msg").textContent=open.length?"open ports: "+open.join(", "):"no port is open for preview (CCT_PLUGIN_PREVIEW_PORTS)";return}
    $("pv-msg").textContent="127.0.0.1:"+port+path+" (through the dash)";
    $("pv-frame").src="/preview/"+port+path;
  }
  $("pv-sizes").addEventListener("click",e=>{const b=e.target.closest("button");if(b){size=b.dataset.size;fit()}});
  $("pv-go").addEventListener("click",go);
  $("pv-port").addEventListener("keydown",e=>{if(e.key==="Enter")go()});
  fetch("/api/preview/ports",{cache:"no-store"}).then(r=>r.json()).then(j=>{
    open=j.ports||[];
    $("pv-ports").innerHTML=open.map(p=>'<option value="'+p+'">').join("");
    if(open.length){$("pv-port").value=open[0];$("pv-msg").textContent="open ports: "+open.join(", ")}
  }).catch(()=>{});
  fit();
})();
