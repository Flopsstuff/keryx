"""The agent: whom the voice model hands the work it cannot do itself, behind one interface.

The conversation is held by xAI's realtime voice model (live.py), which answers by itself and works the speaker and
the MCP servers of the settings file with tools of its own. An agent is one more extension of the bridge: something
that can act for the user (run commands, use their accounts and data, remember across conversations), to which the
model hands a request with `ask_agent`, `steer_agent` and `cancel_agent` (capabilities.py) and whose answer is said
word for word. The speaker works without one: then the model is not offered those tools and its prompt does not speak
of an agent.

Which agent is on is said in the settings file (keryx.toml, settings.py), and read when the bridge starts:

    [agent]
    kind = "hermes"        or "none"

Without that table it is the agent that bridge.env has something of (`configured()`: for Hermes, its address or its
key), and none when it has nothing of any. So an installation from before this table goes on with its agent and no
file edited, and a new one that was given only an xAI key is a speaker without an agent, not a bridge that asks an
address where nobody is.

    hermes.py    Hermes (github.com/NousResearch/hermes-agent), over its API server and nothing else of it

What stays the core's (voice.py's Assistant), with an agent or without: the session (its id, when it was last
active, its phrases kept for the voice model) and the notes, bracketed lines on what happened since the last request
(an interruption, something said on the speaker's own). An agent is handed them; it does not keep them.

What the core needs of an agent is the class below. An agent:

- says whether it can be reached, without anyone waiting for it: `watch()` runs beside the bridge for as long as it
  does, asks (`reach()`), and when the agent is away goes on asking until it is back. The bridge serves the board
  meanwhile. `up` is what was last found out, `why` the reason in words a person can act on, and `wrong` tells a
  setting that is wrong (a key the agent does not take, an address that is something else) from an agent that is
  merely away;
- takes one request (`ask()`): the text, the id of the session it belongs to, the notes it is to know first and the
  speaker's state as "key: value" lines, and gives its answer as a stream of text, piece by piece as it is written.
  Its prompt is its own business, and so is where the notes and the state go in it. What it does meanwhile (its own
  tools) goes to the log. Closing the stream drops the request. An agent that moves a session on by itself says so
  at once (`moved`), and the core follows;
- may take a change to the request under way without starting over (`steer()`): it says whether it took it, and
  then the answer that is coming is the answer to the request as changed. One that cannot, or does not this time,
  says no, and the core drops the request and asks anew;
- is told of a new session (`new_session()`), in case it has anything to open or to forget for one;
- says what it can do, as a few lines for the voice model's prompt (`services()`), from what it keeps: never by
  asking anything when a conversation starts. `collect()` is the asking, done when nothing is kept yet and when a
  person asks for it (`keryx-bridge services --refresh`);
- has a name for the settings file (`name`) and one for the log and for people (`label`).

To add an agent: a module here with a subclass of Agent, listed in KNOWN at the end of this file.
"""

import asyncio
import time

from ..settings import settings
from ..voice import log

NONE = "none"  # the kind that is no agent
RETRY_S = 2.0  # between two tries to reach an agent that is away
RETRY_WRONG_S = 30.0  # and one that answers, but not as it should: a person has to mend a setting first


class Agent:
    """What the core needs of an agent. A subclass fills in `reach()` and `ask()`, and whatever else it has."""

    name = ""  # what [agent] kind says
    label = ""  # its name for the log and for people

    @classmethod
    def add_arguments(cls, parser):
        """Its own options of `keryx-bridge run`, with their settings as defaults."""

    @classmethod
    def configured(cls):
        """Whether the config file has anything of this agent's: then it is the one that is on when the settings
        file does not say."""
        return False

    def __init__(self, args, http):
        self.args = args  # the options; only its own and --verbose are its business
        self.http = http  # the bridge's aiohttp session
        self.up = None  # whether it answered when it was last asked; None before the first try
        self.why = None  # why not, in words a person can act on
        self.wrong = False  # it answers, but a setting is wrong: not a matter of waiting
        self.lost = asyncio.Event()  # a request found it gone: watch() takes up asking again

    def described(self):
        """Where it is and what answered there, in a few words, for the log and `keryx-bridge check`."""
        return self.label

    def check(self):
        """[(state, what, detail)] on its own settings, for `keryx-bridge check`: state True for good, False for
        what has to be mended, None for what is only worth knowing."""
        return []

    async def reach(self):
        """One try to reach it: None when it answers as it should, else why not. Sets `up`, `why` and `wrong`."""
        raise NotImplementedError

    def gone(self, why):
        """A request did not get through: the agent counts as away until watch() has reached it again."""
        self.up, self.why = False, why
        self.lost.set()

    async def watch(self):
        """Runs for as long as the bridge does: finds out whether the agent can be reached and says so in the log,
        once for each thing that is wrong, and goes on asking while it cannot. Nothing waits for this: a request
        made meanwhile is tried all the same, and fails in words if the agent is still away."""
        waiting, said = None, None
        while True:
            self.lost.clear()
            why = await self.reach()
            if why is None:
                if waiting is not None:
                    log(f"{self.label} is up after {time.monotonic() - waiting:.0f} s of waiting")
                log(f"agent: {self.described()}")
                waiting, said = None, None
                await self.reached()
                await self.lost.wait()  # until a request finds it gone
                continue
            if waiting is None:
                waiting = time.monotonic()
            if why != said:
                said = why
                log(f"agent: {why}{'' if why[-1:] in '.?!' else '.'} The speaker works without it meanwhile, and the "
                    "bridge goes on trying")
            await asyncio.sleep(RETRY_WRONG_S if self.wrong else RETRY_S)

    async def reached(self):
        """watch() has reached it, when the bridge starts or after it was away: for what is best done then."""

    def ask(self, text, session, notes=(), status=(), exchange=None, conversation=None, moved=None):
        """One request, answered as an async generator of text, piece by piece as the agent writes it. `text`: what
        is asked, as the conversation worded it. `session`: the id of the core's session it belongs to. `notes`:
        bracketed lines the agent is to know before it. `status`: the speaker's state as "key: value" lines, the
        ones that change least first. `exchange`: voice.py's Exchange, to mark when what happened first.
        `conversation`: for the log lines. `moved(id)`: to be called at once when the agent has moved the session on
        to another id. Closing the generator drops the request. Raises when the agent does not answer or answers
        with an error; whoever asked says so."""
        raise NotImplementedError

    async def steer(self, text, conversation=None):
        """Hands a change to the request under way (the one `ask()` is giving the answer of), for an agent that can
        take one without starting over: True when the agent took it, and then the answer that is coming is the answer
        to the request as changed. False when it cannot (no request under way, the agent has no such thing, it
        refused): then the core drops the request and asks anew. Never raises."""
        return False

    def new_session(self, session):
        """The core has started a new session under this id: for an agent that has to open one, or to forget."""

    def services(self):
        """What the agent can do beyond the obvious, as lines for the voice model's prompt: one a service, `name:
        what it is for`. From what is kept; never waits and never asks."""
        return []

    def services_file(self):
        """Where services() has them from, for a person who wants to see or mend it; None when nowhere."""
        return None

    async def collect(self, again=False):
        """Finds out what services() tells of, where that takes asking the agent, and keeps it: when nothing is kept
        yet, or `again`. None when there was nothing to do, else (whether it came to something, a sentence on it)."""
        return None


def kind():
    """(the agent's kind, why that one, what is wrong with the setting or None): what [agent] kind of the settings
    file says, else the agent the config file has something of, else none. A kind that is no agent here is none,
    and said to be wrong."""
    settings.load()
    said = settings.agent.get("kind")
    if said is None:
        unsaid = f"no [agent] kind in {settings.path}, and the config file has settings of"
        for name, cls in KNOWN.items():
            if cls.configured():
                return name, f"{unsaid} {cls.label}", None
        return NONE, f"{unsaid} no agent", None
    name = str(said).strip().lower()
    if name == NONE or name in KNOWN:
        return name, f"[agent] kind in {settings.path}", None
    return NONE, f"[agent] kind in {settings.path}", (f"[agent] kind = {said!r} is no agent here: it is one of "
                                                       f"{', '.join(list(KNOWN) + [NONE])}")


def add_arguments(parser):
    """The options of every agent there is: which of them is on is not known before the settings are read."""
    for cls in KNOWN.values():
        cls.add_arguments(parser)


def chosen(args, http, quiet=False):
    """The agent that is on, or None when the speaker works without one; the log says which and why."""
    name, why, wrong = kind()
    if wrong and not quiet:
        log(f"settings: {wrong}. The speaker works without an agent")
    if name == NONE:
        if not quiet:
            log(f"agent: none ({why}): the voice model works alone, with its own tools")
        return None
    agent = KNOWN[name](args, http)
    if not quiet:
        log(f"agent: {agent.label} ({why})")
    return agent


# the agents there are, by kind, in the order they are looked for when the settings file does not say; at the end,
# since their modules take what is above from this one
from .hermes import Hermes  # noqa: E402

KNOWN = {cls.name: cls for cls in (Hermes,)}
