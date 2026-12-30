"""Short-lived, per-message navigation for the /operations panel.

Save the prior session (filters and pagination), never a rendered embed. All
returns call show() again so the destination checks permissions and fresh data.
Standalone slash commands retain their own navigation.
"""
from dataclasses import dataclass
import secrets
from utils.member_management_v2 import RosterError


class DestinationChanged(RosterError):
    """The exact alliance or code previously shown is no longer available."""


def check_destination(session, selection, available):
    if getattr(session, "navigation", None) and selection is not None and selection not in available:
        raise DestinationChanged("聯盟或禮品碼已變更，請返回上一頁或重新開啟 /operations。")


@dataclass(frozen=True)
class Entry:
    session: object
    label: tuple[str, str]
    return_method: str = 'show'


class Navigation:
    def __init__(self, root):
        self.root = root
        self.current = root
        self.history = []
        self.busy = False
        self.version = None

    def check(self, session):
        if self.current is not session:
            raise RosterError(self.root.t("畫面已切換，請使用最新面板。", "Use the latest panel."))

    async def navigate(self, source, target, interaction, history, method, kwargs):
        self.check(source)
        self.root.scope(interaction)
        if self.busy:
            raise RosterError(self.root.t("正在載入，請稍候。", "Still loading. Please wait."))
        previous, version = self.history, self.version
        self.busy = True
        self.current, self.history = target, history
        target.navigation = self
        try:
            await getattr(target, method)(interaction, **kwargs)
        except BaseException:
            self.current, self.history, self.version = source, previous, version
            raise
        finally:
            self.busy = False


def check_current(session):
    nav = getattr(session, "navigation", None)
    if nav is not None:
        nav.check(session)


async def visit(source, target, interaction, label, *, method="show", return_method="show", **kwargs):
    nav = getattr(source, "navigation", None)
    if nav is None:
        return await getattr(target, method)(interaction, **kwargs)
    # Never grow the return chain indefinitely when swapping between hubs.
    history = nav.history + [Entry(source, label, return_method)]
    if len(history) > 6:
        history = history[:1] + history[-5:]
    if hasattr(target, "lang"):
        target.lang = nav.root.lang
    await nav.navigate(source, target, interaction, history, method, kwargs)


def return_button(session, view, row):
    nav = getattr(session, "navigation", None)
    if nav is None or not nav.history:
        return False
    zh, en = nav.history[-1].label
    view.button(nav.root.t("返回" + zh, "Back to " + en), "resume", row)
    return True


async def resume(session, interaction):
    nav = getattr(session, "navigation", None)
    if nav is None or not nav.history:
        raise RosterError("請重新開啟 /operations。")
    entry = nav.history[-1]
    parent = entry.session
    if hasattr(session, "lang"):
        nav.root.lang = session.lang
    if hasattr(parent, "lang"):
        parent.lang = nav.root.lang
    try:
        await nav.navigate(session, parent, interaction, nav.history[:-1], entry.return_method, {})
    except DestinationChanged:
        # Do not silently switch the operator to another alliance or gift code.
        # navigate() has restored the source and will recheck permissions.
        root = nav.root
        root.section, root.page = "home", 0
        message = root.t("原聯盟或禮品碼已無法查看，已返回營運首頁。",
                         "The previous alliance or code is unavailable. Returned to home.")
        await nav.navigate(session, root, interaction, [], "show", {"message": message})


def panel_version(session):
    nav = getattr(session, "navigation", None)
    return nav.version if nav else None


def check_version(session, control):
    """A modal or button must belong to this exact rendered screen."""
    nav = getattr(session, "navigation", None)
    if getattr(control, "replaced", False):
        raise RosterError("畫面已更新，請使用最新面板。")
    if nav is not None:
        nav.check(session)
        if getattr(control, "panel_version", None) != nav.version:
            raise RosterError(nav.root.t("此畫面已更新，請從最新面板重新操作。",
                                         "This screen changed. Use the latest panel."))


def prepare_panel(view):
    """Bind operations pages and standalone target confirmations to their render."""
    session = getattr(view, "session", None) or getattr(view, "s", None)
    nav = getattr(session, "navigation", None)
    if nav is not None:
        if session is nav.root:
            return None
        nav.check(session)
    elif not getattr(view, "bind_target", False):
        return None
    version = secrets.token_hex(6)
    for item in view.children:
        prefix, sep, action = item.custom_id.rpartition(":")
        if sep:
            item.custom_id = f"{prefix}:{version}:{action}"
    view.panel_version = version
    return (nav, version) if nav is not None else None
