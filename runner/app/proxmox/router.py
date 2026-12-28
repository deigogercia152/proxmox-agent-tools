import logging

from fastapi import APIRouter, Depends, HTTPException, Path

from .actions import ActionService, GuestNotInPool, PolicyViolation, StepFailed
from .schemas import CreateLxc, CreateVm, GuestOptions, PowerAction

log = logging.getLogger("runner.proxmox")


def build_router(service: ActionService | None) -> APIRouter:
    router = APIRouter(prefix="/proxmox", tags=["proxmox"])

    def actions() -> ActionService:
        if service is None:
            raise HTTPException(status_code=503, detail="Proxmox is not configured")
        return service

    def _guard(call):
        try:
            return call()
        except GuestNotInPool as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except PolicyViolation as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except StepFailed as exc:
            log.exception("Proxmox action failed at step %s", exc.detail["step"])
            raise HTTPException(status_code=502, detail=exc.detail) from exc
        except Exception as exc:  # proxmoxer/requests errors must not leak internals
            log.exception("Proxmox action failed")
            raise HTTPException(status_code=502, detail="Proxmox API call failed") from exc

    @router.get("/policy")
    def get_policy(svc: ActionService = Depends(actions)):
        return svc.describe_policy()

    @router.get("/guests")
    def list_pool_guests(svc: ActionService = Depends(actions)):
        return {"guests": _guard(svc.guests)}

    @router.post("/lxc")
    def create_lxc(body: CreateLxc, svc: ActionService = Depends(actions)):
        return _guard(lambda: svc.create_lxc(body))

    @router.post("/vm")
    def create_vm(body: CreateVm, svc: ActionService = Depends(actions)):
        return _guard(lambda: svc.create_vm(body))

    @router.post("/guests/{vmid}/power")
    def power(body: PowerAction, vmid: int = Path(..., ge=100), svc: ActionService = Depends(actions)):
        return _guard(lambda: svc.power(vmid, body))

    @router.post("/guests/{vmid}/options")
    def set_guest_options(body: GuestOptions, vmid: int = Path(..., ge=100), svc: ActionService = Depends(actions)):
        return _guard(lambda: svc.set_guest_options(vmid, body))

    return router
