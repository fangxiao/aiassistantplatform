"""统一用户行为分析 API + 轻量 2KB 前端埋点 SDK。

- POST /api/analytics/events     公开批量上报(支持 sendBeacon + 可选 Bearer 绑定登录用户)
- POST /api/analytics/identify   匿名访客登录后合并身份(anon_id -> user_id)
- GET  /api/analytics/sdk.js     <2KB 零依赖前端埋点 SDK(一行 <script> 接入任意网站/H5)
- GET  /api/analytics/overview   各垂直应用激活大盘 + 日趋势 + Token 归因(仅 admin)
- GET  /api/analytics/retention  各应用 D1/D3/D7 留存 Cohort 表(仅 admin)
- GET  /api/analytics/funnel     自定义顺序转化漏斗(仅 admin)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.analytics import service as analytics_service
from agentplatform.core.analytics.context import get_app_id
from agentplatform.core.auth.dependencies import get_optional_current_user, require_admin
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session

router = APIRouter(prefix="/analytics", tags=["analytics"])


class AnalyticsEventIn(BaseModel):
    app_id: str | None = Field(default=None, max_length=64)
    distinct_id: str = Field(..., min_length=1, max_length=128)
    user_id: str | None = Field(default=None, max_length=128)
    session_id: str | None = Field(default=None, max_length=128)
    event_name: str = Field(..., min_length=1, max_length=64)
    plugin_id: str | None = Field(default=None, max_length=128)
    props: dict[str, Any] | None = None


class BatchEventsIn(BaseModel):
    events: list[AnalyticsEventIn] = Field(..., min_length=1, max_length=50)


class IdentifyIn(BaseModel):
    app_id: str | None = Field(default=None, max_length=64)
    anon_id: str = Field(..., min_length=1, max_length=128)
    user_id: str = Field(..., min_length=1, max_length=128)


@router.post("/events")
async def post_analytics_events(
    payload: BatchEventsIn,
    session: AsyncSession = Depends(get_session),
    user: User | None = Depends(get_optional_current_user),
) -> dict:
    """批量上报前端行为事件(支持匿名访客与登录用户)。"""
    accepted = await analytics_service.ingest_events(
        session,
        [e.model_dump() for e in payload.events],
        default_app_id=get_app_id(),
        authed_user_id=str(user.id) if user else None,
        source="web",
    )
    await session.commit()
    return {"ok": True, "accepted": accepted}


@router.post("/identify")
async def post_analytics_identify(
    payload: IdentifyIn,
    session: AsyncSession = Depends(get_session),
    user: User | None = Depends(get_optional_current_user),
) -> dict:
    """将匿名 anon_id 的历史行为合并到登录后的 user_id。"""
    merged = await analytics_service.identify_user(
        session,
        app_id=payload.app_id or get_app_id(),
        anon_id=payload.anon_id,
        user_id=str(user.id) if user and not payload.user_id else payload.user_id,
    )
    await session.commit()
    return {"ok": True, "merged_rows": merged}


_SDK_JS_TEMPLATE = """(function(w,d){
  var s=d.currentScript, app=(s&&s.getAttribute('data-app'))||'web';
  var ep=(s&&s.getAttribute('data-endpoint'))||'__ENDPOINT__';
  var K='ap_anon_id', S='ap_sess_id', uid=null;
  function rid(p){return p+'_'+Math.random().toString(36).slice(2,10)+Date.now().toString(36);}
  function gid(){try{var v=localStorage.getItem(K);if(!v){v=rid('anon');localStorage.setItem(K,v);}return v;}catch(e){return rid('anon');}}
  function gsid(){try{var v=sessionStorage.getItem(S);if(!v){v=rid('s');sessionStorage.setItem(S,v);}return v;}catch(e){return rid('s');}}
  var aid=gid(), sid=gsid(), q=[], tm=null;
  function send(url,body){
    var data=JSON.stringify(body);
    try{
      if(navigator.sendBeacon){
        var b=new Blob([data],{type:'application/json'});
        if(navigator.sendBeacon(url,b)) return;
      }
    }catch(e){}
    try{fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-App-Id':app},body:data,keepalive:true});}catch(e){}
  }
  function flush(){if(!q.length)return;var batch=q.splice(0,30);send(ep+'/events',{events:batch});}
  function track(ev,props,pluginId){
    if(!ev)return;
    q.push({app_id:app,distinct_id:aid,user_id:uid,session_id:sid,event_name:ev,plugin_id:pluginId||null,props:Object.assign({path:location.pathname,ref:d.referrer||''},props||{})});
    if(q.length>=5){clearTimeout(tm);flush();}else{clearTimeout(tm);tm=setTimeout(flush,1500);}
  }
  function identify(newUid){if(!newUid)return;uid=String(newUid);send(ep+'/identify',{app_id:app,anon_id:aid,user_id:uid});}
  w.apTrack={init:function(o){if(o&&o.appId)app=o.appId;if(o&&o.endpoint)ep=o.endpoint;},track:track,identify:identify,flush:flush,getAnonId:function(){return aid;}};
  w.addEventListener('pagehide',flush);
  d.addEventListener('visibilitychange',function(){if(d.visibilityState==='hidden')flush();});
  if(!s||s.getAttribute('data-auto-pv')!=='false'){track('page_view');}
})(window,document);
"""


@router.get("/sdk.js")
async def analytics_sdk_js(request: Request) -> Response:
    """零依赖 <2KB 前端行为埋点 SDK。"""
    base = str(request.base_url).rstrip("/")
    endpoint = f"{base}/api/analytics"
    js = _SDK_JS_TEMPLATE.replace("__ENDPOINT__", endpoint)
    return Response(
        content=js,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/overview")
async def analytics_overview(
    days: int = Query(default=14, ge=1, le=90),
    app_id: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    _admin: User = Depends(require_admin),
) -> dict:
    """各垂直应用激活率、DAU/WAU、日趋势与 Token 归因(仅 admin)。"""
    return await analytics_service.get_overview(session, days=days, app_id=app_id)


@router.get("/retention")
async def analytics_retention(
    days: int = Query(default=14, ge=1, le=90),
    app_id: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    _admin: User = Depends(require_admin),
) -> dict:
    """按首访日(Cohort)统计 D1/D3/D7 留存率(仅 admin)。"""
    return await analytics_service.get_retention(session, days=days, app_id=app_id)


@router.get("/funnel")
async def analytics_funnel(
    steps: str = Query(
        default="page_view,chat_send",
        description="逗号分隔的漏斗步骤事件名,如 page_view,feature_click,chat_send",
    ),
    days: int = Query(default=14, ge=1, le=90),
    app_id: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    _admin: User = Depends(require_admin),
) -> dict:
    """顺序转化漏斗统计(仅 admin)。"""
    step_list = [s.strip() for s in steps.split(",") if s.strip()]
    if len(step_list) < 2 or len(step_list) > 8:
        raise HTTPException(
            status_code=422,
            detail={"code": "validation_error", "message": "steps 需包含 2~8 个事件名"},
        )
    return await analytics_service.get_funnel(session, steps=step_list, days=days, app_id=app_id)
