(function(){
  // Diff tab: read an agent's changes, comment on lines, send all comments as ONE message to that agent through the core /api/send.
  // Everything shown comes from an agent's repo, so the page is built with createElement + textContent only (tests/test_diffreview.py checks it).
  const root=document.getElementById("dr-root"),OPEN_LINES=400,AROUND=2,MAX=190000,DRAFT="dashDiffDraft:";   // MAX: below the dashboard's own cap (SEND_MAX, 200000)
  const UNKNOWN="may have arrived, check the chat",QUEUED="queued, the dashboard retries",STALE="changed since you wrote it";
  const el=(tag,cls,text,attrs)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=text;for(const k in attrs||{})n.setAttribute(k,attrs[k]);return n};
  document.head.appendChild(el("style","",`#dr-root .dr-bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px}#dr-root select{max-width:100%}
.dr-file{border:1px solid var(--line);border-radius:6px;margin-bottom:8px;background:var(--card)}.dr-file>summary{cursor:pointer;padding:6px 8px;overflow-wrap:anywhere}
.dr-code{overflow-x:auto;font:12px/1.5 ui-monospace,monospace}.dr-row{display:flex;align-items:center;white-space:pre;tab-size:4;min-width:max-content}
#dr-root .dr-row button{min-height:0;font:inherit;color:var(--dim);background:none;border:0;padding:0 6px;min-width:88px;text-align:right;cursor:pointer;white-space:pre}#dr-root .dr-row button:is(:hover,:focus-visible){color:var(--acc);text-decoration:underline}@media(pointer:coarse){#dr-root .dr-row button{min-height:28px}}
.dr-add{background:color-mix(in srgb,var(--ok) 13%,transparent)}.dr-del{background:color-mix(in srgb,var(--bad) 15%,transparent)}.dr-hunk{color:var(--dim);padding:2px 6px}
.dr-note{border-left:3px solid var(--acc);margin:4px 8px;padding:4px 8px;max-width:700px;white-space:pre-wrap;overflow-wrap:anywhere}#dr-root textarea{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:6px 8px;width:100%;max-width:700px;box-sizing:border-box;display:block;margin:4px 0}
.dr-tray{border-top:1px solid var(--line);padding-top:8px;margin-top:12px}.dr-sent{opacity:.65;border-left-color:var(--ok)}.dr-unknown,.dr-stale{border-left-color:var(--bad)}.dr-exact{max-width:700px;max-height:240px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;border:1px dashed var(--line);border-radius:6px;padding:6px 8px;margin:4px 0}.dr-n-add{color:var(--ok)}.dr-n-del{color:var(--bad)}`));
  const bar=el("div","dr-bar"),who=el("select","","",{"aria-label":"agent",id:"dr-agent"}),base=el("select","","",{"aria-label":"compare with",id:"dr-base"});
  const again=el("button","","refresh",{id:"dr-refresh"}),msg=el("div","sub","",{id:"dr-msg",role:"status"}),list=el("div","","",{id:"dr-files"}),tray=el("div","dr-tray","",{id:"dr-tray"});
  for(const[v,t]of[["main","since it left main"],["head","not committed yet"]]){const o=el("option","",t);o.value=v;base.append(o)}
  bar.append(who,base,again);tray.hidden=true;
  root.append(el("h2","","Review an agent's changes"),bar,msg,list,tray);
  let data=null,comments=[],note="",turn=0,sending=false,inAir=null,result="";

  // ---- the draft: kept per agent (its cct id, not its name) AND folder in this browser, so a new agent under an old name never gets another's lines.
  // A comment is `sent` once handed over, or `unknown` when nobody can say; both stay until the human removes them and neither goes out again by itself.
  const slot=(uuid,tree)=>DRAFT+uuid+"\n"+tree,key=c=>JSON.stringify({...c,sent:undefined,unknown:undefined,flying:undefined});
  const whole=(text,extra)=>({overall:true,text,...extra});   // an overall note that already left the box
  function read(uuid,tree){
    try{
      const d=JSON.parse(localStorage.getItem(slot(uuid,tree))||"null");
      if(d&&Array.isArray(d.comments)){
        let note=String(d.note||"");
        for(const c of d.comments)if(c.flying){delete c.flying;c.unknown=UNKNOWN}   // the page went away while it was on its way
        if(d.flying&&note===d.flying){d.comments.push(whole(note,{unknown:UNKNOWN}));note=""}
        return{comments:d.comments,note};
      }
    }catch(e){}
    return{comments:[],note:""};
  }
  const write=(uuid,tree,name,d)=>{try{if(d.comments.length||d.note)localStorage.setItem(slot(uuid,tree),JSON.stringify({...d,name}));else localStorage.removeItem(slot(uuid,tree))}catch(e){}};
  const save=()=>write(data.uuid,data.tree,data.name,{comments,note,flying:inAir&&inAir.at===slot(data.uuid,data.tree)&&inAir.note||undefined});
  // a private refusal (or an agent no longer listed): the repo's lines leave this browser, the human's own words stay
  function strip(gone){
    for(const k of Object.keys(localStorage)){
      if(!k.startsWith(DRAFT))continue;
      try{   // per draft: one that cannot be read is left as it is and must not keep the others' lines here
        const d=JSON.parse(localStorage.getItem(k));
        if(!gone(d.name))continue;
        d.comments=d.comments.map(c=>c.overall?c:{...c,quote:"",around:[]});localStorage.setItem(k,JSON.stringify(d));
      }catch(e){}
    }
  }
  // the lines around one diff row, exactly as /api/diff returned them
  const rows=h=>h.lines.filter(l=>l[0]!=="\\");
  function lineAt(c,h,i){
    const all=rows(h),from=Math.max(0,i-AROUND),[kind,old,neu,text]=all[i];
    return{path:c,side:kind==="-"?"old":"new",line:kind==="-"?old:neu,quote:kind+text,around:all.slice(from,i+AROUND+1).map(l=>l[0]+l[3]),at:i-from};
  }
  const same=(a,b)=>a.path===b.path&&a.side===b.side&&a.line===b.line;
  const present=(d,c)=>d.files.some(f=>f.path===c.path&&f.hunks.some(h=>rows(h).some((l,i)=>{const now=lineAt(f.path,h,i);return same(now,c)&&now.quote===c.quote&&JSON.stringify(now.around)===JSON.stringify(c.around)&&now.at===c.at})));
  const waiting=c=>!c.sent&&!c.unknown;
  const pending=()=>comments.filter(c=>waiting(c)&&!c.overall&&present(data,c));
  function settle(d,batch,sentNote,how){   // how the send ended, written onto what was in it
    const keys=new Set(batch.map(key));
    for(const c of d.comments)if(keys.has(key(c))){delete c.flying;delete c.unknown;if(how==="unknown")c.unknown=UNKNOWN;else if(how!=="refused")c.sent=how==="queued"?QUEUED:"sent"}
    delete d.flying;
    if(sentNote&&how!=="refused"){
      const i=d.comments.findIndex(c=>c.overall&&c.unknown&&c.text===sentNote);if(i>=0)d.comments.splice(i,1);
      if(d.note===sentNote)d.note="";
      if(how==="unknown")d.comments.push(whole(sentNote,{unknown:UNKNOWN}));
    }
    return d;
  }

  // ---- the diff
  const where=c=>c.overall?"overall note":JSON.stringify(c.path)+":"+c.line+(c.side==="old"?" (removed line)":"");
  const state=c=>c.sent?["dr-sent",c.sent]:c.unknown?["dr-unknown",c.unknown]:data&&!c.overall&&!present(data,c)?["dr-stale",STALE]:["dr-pending",""];
  const noteBox=c=>{const[cls,label]=state(c),n=el("div","dr-note "+(cls==="dr-pending"?"":cls),(label?label+": ":"")+c.text);n.dataset.at=where(c);return n};
  function editor(row,c){
    if(row.nextElementSibling&&row.nextElementSibling.classList.contains("dr-edit"))return row.nextElementSibling.querySelector("textarea").focus();
    const box=el("div","dr-note dr-edit"),t=el("textarea","","",{rows:"3","aria-label":"comment on "+where(c)}),ok=el("button","","add comment"),no=el("button","","cancel");
    const add=()=>{if(!t.value.trim())return t.focus();const done={...c,text:t.value.trim()};comments.push(done);save();box.replaceWith(noteBox(done));drawTray()};
    ok.onclick=add;no.onclick=()=>box.remove();
    t.onkeydown=e=>{if(e.key==="Enter"&&(e.ctrlKey||e.metaKey)){e.preventDefault();add()}else if(e.key==="Escape")box.remove();e.stopPropagation()};
    box.append(t,ok,no);row.after(box);t.focus();
  }
  function drawFile(f,into){
    if(f.secret)return into.append(el("div","dr-hunk","not shown: the name says it may hold a secret"));
    for(const h of f.hunks){
      into.append(el("div","dr-hunk",h.head));
      let at=-1;
      for(const[kind,old,neu,text]of h.lines){
        if(kind==="\\"){into.append(el("div","dr-hunk",text.trim()));continue}
        const c=lineAt(f.path,h,++at);
        const row=el("div","dr-row"+(kind==="+"?" dr-add":kind==="-"?" dr-del":"")),b=el("button","",String(old||"").padStart(5)+String(neu||"").padStart(6),{type:"button","aria-label":"comment on "+where(c)});
        b.onclick=()=>editor(row,c);row.append(b,el("span","",kind+text));into.append(row);
        for(const x of comments)if(!x.overall&&same(x,c)&&x.quote===c.quote)into.append(noteBox(x));
      }
    }
    if(f.cut)into.append(el("div","dr-hunk",f.cut+" more lines are not shown"));
    if(!f.hunks.length)into.append(el("div","dr-hunk",f.binary?"binary or very large file":"no text changes"));
  }
  function draw(){
    list.replaceChildren(...data.files.map(f=>{
      const d=el("details","dr-file"),s=el("summary","",(f.old_path?f.old_path+" -> ":"")+f.path+" "),code=el("div","dr-code");
      s.append(el("span","sub",f.status+(f.mode?", mode "+f.mode:"")+(f.secret?", not shown":"")+" "));if(!f.secret)s.append(el("span","dr-n-add","+"+f.add+" "),el("span","dr-n-del","-"+f.del));
      let drawn=false;const fill=()=>{if(d.open&&!drawn){drawn=true;drawFile(f,code)}};   // a file's lines are built when it is first opened
      d.append(s,code);d.addEventListener("toggle",fill);d.open=f.add+f.del<=OPEN_LINES&&data.files.length<=30;fill();return d}));
    const cut=[data.cut?"the diff is very large: the end is cut off":"",data.untracked_left_out?data.untracked_left_out+" new files are not shown":""].filter(Boolean);
    msg.textContent=[data.files.length?data.files.length+(data.files.length===1?" file":" files")+" changed":"no changes",data.tree,data.branch+" at "+data.head,data.base==="head"?"compared with the last commit":data.ref?"compared with where it left "+data.ref:"no main branch found: compared with the last commit",...cut,data.files.length?"click a line number to comment":""].filter(Boolean).join(" - ");
    drawTray();
  }

  // ---- the comments and the one message
  // The fixed first line keeps it from ever starting like a command; every line from the repo starts with ">" so it cannot pass for the human's words.
  function compose(d,batch,overall){
    const vs=d.base==="head"||!d.ref?"uncommitted changes":"changes since "+d.ref,n=batch.length;
    return["Review of your "+vs+" in "+JSON.stringify(d.tree)+" (at "+d.head+")"+(n?": "+n+(n===1?" comment.":" comments."):"."),
      ...batch.map((c,i)=>(i+1)+". "+where(c)+"\n"+c.around.map((l,k)=>(k===c.at?"> * ":">   ")+(l.length>200?l.slice(0,200)+"…":l)).join("\n")+"\n"+c.text),...(overall.trim()?[(n?"Overall: ":"")+overall.trim()]:[])].join("\n\n");
  }
  function drawTray(){
    tray.hidden=!data||!(data.files.length||comments.length||result);
    if(!data)return;
    const t=el("textarea","",undefined,{rows:"2",id:"dr-note","aria-label":"overall note",placeholder:"overall note (optional)"}),go=el("button","",sending?"sending...":"send to "+data.name,{id:"dr-send"});
    const exact=el("pre","dr-exact","",{id:"dr-exact","aria-label":"the message as it will be sent"}),long=el("div","sub","",{id:"dr-long",role:"alert"});
    const preview=()=>{
      const batch=pending(),any=batch.length||note.trim(),text=any?compose(data,batch,note):"";
      go.disabled=sending||!any||!data.uuid||text.length>MAX;exact.textContent=text;exact.hidden=!any;
      long.textContent=!data.uuid?"cct has no id for this agent: it cannot be sent from here":text.length>MAX?"too long to send: "+text.length+" of "+MAX+" characters, remove a comment":"";
    };
    t.value=note;t.oninput=()=>{note=t.value;save();preview()};t.onkeydown=e=>e.stopPropagation();go.onclick=send;preview();
    const entry=c=>{
      const[cls,label]=state(c),n=el("div","dr-note "+cls,(label?label+": ":"")+where(c)+"\n"+c.text+" "),x=el("button","","remove",{"aria-label":"remove comment on "+where(c)});
      x.disabled=sending;x.onclick=()=>{comments=comments.filter(o=>o!==c);save();draw()};n.append(x);
      if(c.unknown){   // never offered as a plain send: this first press puts it back, the send button is the second
        const again=el("button","","send again",{"aria-label":"send again "+where(c)});again.disabled=sending;
        again.onclick=()=>{if(c.overall){note=[note,c.text].filter(Boolean).join("\n");comments=comments.filter(o=>o!==c)}else delete c.unknown;save();draw()};n.append(again);
      }
      return n};
    const open=comments.filter(waiting),n=pending().length;
    tray.replaceChildren(el("b","",n+(n===1?" comment":" comments")+" to send as one message"),...open.map(entry),t,exact,long,go,el("div","sub",result,{id:"dr-result",role:"status"}),...comments.filter(c=>!waiting(c)).map(entry));
  }
  async function outcome(id){   // the dashboard's send queue does the delivery; ask it how it went
    for(;;){
      await new Promise(z=>setTimeout(z,700));
      let r,j;try{r=await fetch("/api/send-status?id="+encodeURIComponent(id),{cache:"no-store"});j=await r.json()}catch(e){continue}
      if(r.status===404)return{lost:true,label:"the dashboard lost track of this message: check the agent before you send it again"};
      if(j.state==="done")return j.result||{label:"no result"};
    }
  }
  async function send(){
    const shown=data,{name,uuid,tree,base:since}=shown,batch=pending(),sentNote=note,text=compose(shown,batch,sentNote);let j,how="refused";
    sending=true;result="";drawTray();
    const open=()=>data&&data.uuid===uuid&&data.tree===tree;
    let fresh;
    try{   // read again first: the agent may have turned private, the name may be another agent now, or a noted line may have moved
      fresh=await get("?name="+encodeURIComponent(name)+"&base="+since);
      if(fresh.uuid!==uuid||fresh.tree!==tree)j={label:"not sent: this is not the agent or folder the notes were written for, refresh first"};
      else if(!batch.every(c=>present(fresh,c)))j={label:"not sent: a line you commented on changed since you wrote it, look again"};
      else if(compose(fresh,batch,sentNote)!==text)j={label:"not sent: the message changed, check the preview and send again"};
    }catch(e){
      j={label:"not sent: "+e.message};
      if(e.private){strip(x=>x===name);if(data&&data.name===name){data=null;list.replaceChildren();tray.hidden=true;msg.textContent=e.message}}
    }
    if(!j){
      // kept in the draft: a page that goes away now must not offer these again. Another agent may be on screen by now: then it is the stored draft.
      const d=open()?{comments,note}:read(uuid,tree),keys=new Set(batch.map(key));
      for(const c of d.comments)if(keys.has(key(c)))c.flying=true;
      inAir={at:slot(uuid,tree),note:sentNote};write(uuid,tree,name,{...d,flying:sentNote});
      try{
        const r=await fetch("/api/send",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name,text})});
        j=await r.json();if(r.status===202&&j.pending)j=await outcome(j.send_id);
        if(r.status===504)j.unknown=true;
      }catch(e){j={unknown:true,label:"the dashboard did not answer"}}
      // rc 5: typed, no turn seen. rc 8: held in the pane. rc 9: cct holds it and delivers later. No rc and a warning: timed out.
      how=j.retry_queued||j.rc===9?"queued":j.unknown||j.lost||j.rc===5||j.rc===8||(!j.ok&&j.rc==null&&j.kind==="warn"&&!j.cancelled&&!j.dup)?"unknown":j.ok?"sent":"refused";
    }
    sending=false;inAir=null;
    const line=(how==="refused"?"not sent, your comments are kept: ":how==="unknown"?UNKNOWN+": ":"")+(j.label||j.error||"sent");
    if(open()){
      ({comments,note}=settle({comments,note},batch,sentNote,how));save();
      if(fresh&&fresh.uuid===uuid&&fresh.tree===tree)data=fresh;
      result=line;draw();
    }else{
      write(uuid,tree,name,settle(read(uuid,tree),batch,sentNote,how));toast(name+": "+line,how!=="sent");if(data)drawTray();
    }
  }

  // ---- loading
  async function get(q){const r=await fetch("/api/diff"+q,{cache:"no-store"}),j=await r.json();if(!r.ok)throw Object.assign(new Error(j.error||"HTTP "+r.status),{private:!!j.private});return j}
  async function agents(){
    try{
      const j=await get(""),was=who.value,first=el("option","","choose an agent");first.value="";
      const listed=new Set(j.agents.map(a=>a.name));strip(n=>!listed.has(n));
      who.replaceChildren(first,...j.agents.map(a=>{const o=el("option","",a.name+(a.live?"":" (asleep)"));o.value=a.name;return o}));who.value=was;if(who.selectedIndex<0)who.value="";
      if(!who.value)msg.textContent=j.agents.length?"choose an agent to see its changes":"no agents on this machine";
    }catch(e){if(e.private)strip(()=>true);msg.textContent="the agent list could not be loaded: "+e.message}
  }
  async function load(){
    const name=who.value,mine=++turn;
    if(!data||data.name!==name){data=null;list.replaceChildren();tray.hidden=true;result=""}
    if(!name)return agents()
    msg.textContent="reading the changes...";
    try{
      const j=await get("?name="+encodeURIComponent(name)+"&base="+base.value);
      if(mine!==turn)return;   // another agent was chosen meanwhile
      if(!data||data.uuid!==j.uuid||data.tree!==j.tree){({comments,note}=read(j.uuid,j.tree));result=""}
      data=j;draw();
    }catch(e){
      if(e.private)strip(x=>x===name);
      if(mine!==turn)return;
      if(e.private){data=null;list.replaceChildren();tray.hidden=true}
      msg.textContent=e.message;
    }
  }
  who.onchange=base.onchange=again.onclick=()=>load();
  // the page shows the tab after this script ran, on a click and on a direct visit to /diff alike
  const main=document.getElementById("diff");new MutationObserver(()=>{if(!main.hidden&&!data)agents()}).observe(main,{attributes:true,attributeFilter:["hidden"]});
})();
