// Trade analyzer and trade suggestions. Delegated, so panels added after page load (the website) work too.
(function(){
const R=0.8;  // each extra asset on a side counts this much of the one before it
const pkg=vs=>[...vs].sort((a,b)=>b-a).reduce((t,v,k)=>t+v*R**k,0);
const boxes=(w,side)=>[...w.querySelectorAll('.ta-side[data-side='+side+'] input')];
const nm=i=>i.closest('.ta-row').querySelector('.nm').textContent;
function verdict(w){
  const out=w.querySelector('.ta-out');
  const g=boxes(w,'give').filter(i=>i.checked).map(i=>+i.dataset.v),r=boxes(w,'get').filter(i=>i.checked).map(i=>+i.dataset.v);
  out.className='ta-out';
  if(!g.length||!r.length){out.textContent='Tick players on both sides.';return;}
  const a=Math.round(pkg(g)),b=Math.round(pkg(r)),d=b-a,even=Math.abs(d)<=0.1*Math.max(a,b,1);
  if(!even)out.classList.add(d>0?'win':'lose');
  out.textContent='You give '+a+', you get '+b+'. '+(even?'About even.':d>0?'You win this trade by '+d+'.':'You lose this trade by '+(-d)+'.');
}
const OFFERS=[
  ['aggr','Aggressive',0.85,'Less than he is worth. They may say no, but you keep more.',r=>r>=0.75&&r<0.95],
  ['fair','Fair',1.0,'About equal value on both sides.',r=>r>=0.9&&r<=1.1],
  ['guar','Guarantee',1.15,'A small overpay so it is hard to turn down.',r=>r>=1.12&&r<=1.35]];
function suggest(w){
  const sel=w.querySelector('.ts select'),out=w.querySelector('.ts-out');
  const target=boxes(w,'get').find(i=>i.dataset.k===sel.value);
  out.replaceChildren();
  if(!target)return;
  const T=+target.dataset.v;
  // shortcut: offers use your 15 most valuable players, up to 3 at a time; widen if offers look thin
  const mine=boxes(w,'give').filter(i=>+i.dataset.v>0).sort((a,b)=>b.dataset.v-a.dataset.v).slice(0,15),combos=[];
  for(let i=0;i<mine.length;i++){combos.push([mine[i]]);
    for(let j=i+1;j<mine.length;j++){combos.push([mine[i],mine[j]]);
      for(let k=j+1;k<mine.length;k++)combos.push([mine[i],mine[j],mine[k]]);}}
  const val=c=>pkg(c.map(i=>+i.dataset.v));
  for(const [cls,name,share,blurb,fits] of OFFERS){
    const goal=T*share,best=combos.filter(c=>fits(val(c)/T))
      .sort((x,y)=>x.length-y.length||Math.abs(val(x)-goal)-Math.abs(val(y)-goal))[0];  // fewest players, then closest
    const card=document.createElement('div');card.className='offer '+cls;
    const h=document.createElement('h5');h.textContent=name;
    const p=document.createElement('p');p.className='note';p.textContent=blurb;
    card.append(h,p);
    if(!best){const n=document.createElement('p');n.textContent='Nothing on your roster fits this offer.';card.append(n);}
    else{
      const ul=document.createElement('ul');
      for(const i of best){const li=document.createElement('li');li.textContent=nm(i)+' ('+i.dataset.v+')';ul.append(li);}
      const v=document.createElement('p');
      v.textContent='You give '+Math.round(val(best))+' for '+Math.round(T)+' ('+Math.round(val(best)/T*100)+'% of his value).';
      const b=document.createElement('button');b.type='button';b.textContent='Load into the analyzer';
      b.dataset.give=best.map(i=>i.dataset.k).join(' ');b.dataset.get=target.dataset.k;
      card.append(ul,v,b);
    }
    out.append(card);
  }
}
document.addEventListener('change',e=>{
  const w=e.target.closest('.ta-wrap');if(!w)return;
  if(e.target.closest('.ts'))suggest(w);else verdict(w);
});
document.addEventListener('click',e=>{
  const b=e.target.closest('.offer button');if(!b)return;
  const w=b.closest('.ta-wrap'),want=new Set([...b.dataset.give.split(' '),b.dataset.get]);
  for(const i of [...boxes(w,'give'),...boxes(w,'get')])i.checked=want.has(i.dataset.k);
  verdict(w);w.querySelector('.ta').scrollIntoView({behavior:'smooth',block:'nearest'});
});
})();
