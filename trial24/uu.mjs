// 仅在悠悠正常商品页切换在售和求购。只导出白名单行情字段。
const fs = await import("node:fs/promises");
const {createHash}=await import("node:crypto");
const here = new URL("./", import.meta.url);
const items = JSON.parse(await fs.readFile(new URL("watch.json",here),"utf8"));
const plan = JSON.parse(await fs.readFile(new URL("plan.json",here),"utf8"));
const taskName="CS2-api-check";
const space=(await listTaskSpaces()).find(x=>x.name===taskName);
if(!space || space.ownership!=="agent") throw Error("浏览器任务不可用或已移交");
const task=await useTaskSpace(taskName);
const p=task.page("p2");
if(new URL(await p.url()).origin!=="https://www.youpin898.com") throw Error("商品页已变化");
const rows=[];
const pricePath="/api/homepage/pc/goods/market/queryOnSaleCommodityList";
const buyPath="/api/youpin/bff/trade/purchase/order/getTemplatePurchaseOrderListPC";
const fields=["purchaseNo","purchasePrice","surplusQuantity","abradeText","fadeText","specialStyle","typeId","type","purchaseLabelList","templateId"];
function deadline(){
 if(Date.now()/1000>=Math.min(plan.stop,plan.start+plan.slot*60+135))throw Error("到期");
}
async function capture(path, action){
 deadline();
 await p.events();
 const then=Date.now();
 await action();
 const end=Math.min(then+12000,plan.stop*1000);
 let req;
 while(Date.now()<end){
   const events=await p.events();
   for(const e of events){
     if(e.method==="Network.responseReceived" && ["XHR","Fetch"].includes(e.params.type)){
       const url=new URL(e.params.response.url);
       if(url.hostname==="pc-api.youpin898.com"&&url.pathname===path){
         if(e.params.response.status!==200)throw Error("HTTP"+e.params.response.status);
         req=e.params.requestId;
       }
     }
     if(req && e.method==="Network.loadingFinished" && e.params.requestId===req){
       const resp=await p.cdp("Network.getResponseBody",{requestId:req});
       const d=JSON.parse(resp.base64Encoded?Buffer.from(resp.body,"base64").toString():resp.body);
       if((d.Code??d.code)!==0)throw Error("平台拒绝");
       return [d,Date.now()/1000,Date.now()-then];
     }
   }
   await new Promise(resolve=>setTimeout(resolve,120));
 }
 throw Error("超时");
}
let failed=false;
try{
 await p.cdp("Network.enable");
 for(const [id,name] of Object.entries(items)){
   const line={id,at:Date.now()/1000,offers:[],orders:[]};
   try{
     const [j,at,ms]=await capture(pricePath,()=>p.goto("https://www.youpin898.com/market/goods-list?listType=10&templateId="+id+"&gameId=730",{timeout:15000}));
     line.ms=ms;line.at=at;line.stock=j.TotalCount;
     if(j.Data.some(r=>String(r.templateId)!==id))throw Error("规格不符");
     line.offers=j.Data.filter(r=>r.canSold===1&&Number(r.price)>0).map(r=>
       [String(r.id),Number(r.price),r.abrade==null?null:Number(r.abrade),r.publishTime==null?null:(Number(r.publishTime)||Date.parse(r.publishTime))]);
     await p.waitForFunction(()=>document.body.innerText.includes("当前求购")&&document.querySelector('tbody tr')?.innerText.includes('¥'),undefined,{timeout:6000});
     if(await p.evaluate(()=>document.body.innerText.split("饰品市场").slice(0,2).join('\n').includes('登录')))throw Error("登录失效");
     const buyStart=Date.now();
     const seen=new Set();
     for(let index=1;index<=10;index++){
       await p.snapshot({scope:"full_page"});
       const [reply,atBuy]=await capture(buyPath,async()=>{
         if(index===1) await p.click('loc=role:tab[name*="当前求购"]');
         else await p.click('loc=css:[role="tabpanel"][aria-hidden="false"] div[class*="paginationItem"]:text-is("下一页")');
       });
       const book=reply.data;
       line.total=book.total;line.buy_at=atBuy;line.buy_ms=Date.now()-buyStart;
       const prev=seen.size;
       for(const x of book.purchaseOrderResponseList){
         if(String(x.templateId)!==id)throw Error("规格不符");
         if(!x.purchaseNo||seen.has(String(x.purchaseNo)))continue;
         seen.add(String(x.purchaseNo));
         const order=Object.fromEntries(fields.map(k=>[k,x[k]]));
         order.purchaseNo=createHash('sha256').update(String(x.purchaseNo)).digest('hex').slice(0,24);
         line.orders.push(order);
       }
       if(!Number.isInteger(line.total)||seen.size>=line.total||seen.size===prev)break;
       // 抽查时才读全册，日常只看首页，预留分页预算。
       if(!plan.deep && index>=1)break;
     }
   }catch(e){
     line.issue=/^(HTTP\d+|规格不符|登录失效|平台拒绝|到期|超时)$/.test(e.message)?e.message:"页面未就绪";
     failed=true;
   }
   rows.push(line);
   if(failed)break;
 }
}finally{
 await p.cdp("Network.disable").catch(()=>{});
}
console.log("TRIAL_RESULT "+JSON.stringify({slot:plan.slot,rows,failed}));
