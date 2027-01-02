"""What the speaker can do, each thing described once: the registry of capabilities.

A capability is a name, a description, its arguments, the function that carries it out, and who may see it. The
registry has two faces. Inward, the voice model's functions (live.py: `Registry.functions()` goes into the session's
`tools`, and `LiveConversation.tool()` carries out a call). Outward, the tools of the bridge's own MCP server
(mcpserver.py: `Registry.tools()` and `Registry.call()`), for the agent and any other that is given a token. The
HTTP endpoints and the shell scripts over them stay, for people, and call the same code as a capability does
(server.py: `Link.set_volume`, `Bridge.mute`, `Bridge.answer_say`, `Music.control` and the rest).

Three things about a capability are not the same for the two faces, and are said here:
- who sees it (`voice`, `outside`), and whether it is there at all right now (`available`: a wake log is kept, a
  music provider that is on can do it, there is a channel for music to the board, the bridge has an agent);
- its wording: the voice model's descriptions were tuned by ear on a real speaker and are not to be reworded, so
  where one does not fit a client outside ("once your goodbye has been said"), the capability has a second
  description, and if need be other arguments, for outside;
- how the conversation goes on around a call of the voice model's (`pattern`). A client outside just waits for the
  answer; the voice model is in the middle of a turn, and what it is owed after a call depends on what it called:

  AT_ONCE  the answer is known without waiting and goes back at once. The model gets a turn after it only if it
           called without a word (it has said nothing of what it is doing), was refused (it has just promised the
           user something that is not happening) or was told to do something more (a "now" in the answer). Never
           after a capability that is `final`: the goodbye was its turn.
  BOARD    the answer waits for the board, a moment. The model gets a turn if it had not spoken by the time it
           called, or if it did not work.
  SLOW     the answer waits for something that can take seconds: a player, another program. The model says nothing
           before it has the answer, so it always gets a turn then: one for all such calls it made together
           (`LiveConversation.calling` counts them). What is wrong with the arguments is known without waiting:
           then the handler gives its answer at once, and that is a refusal as under AT_ONCE.

  `LiveConversation.tool()` is the one place that applies them.

A handler is `handler(bridge, caller, arguments)`: the Bridge (server.py), a Caller that says who is asking, and the
arguments as a dict. It returns the answer, a dict with "error" in it when the thing was not done, or something to
await that gives it. A few of them act differently for the two kinds of caller, which is why they are told:
`end_conversation` and `mute_microphone` are the voice model's own goodbye in a conversation, and an order from
outside otherwise.

The tools of the MCP servers the bridge is a client of (mcp.py) are not here: they are not the speaker's own.
"""

import inspect
import math
import re

from .providers import KINDS, LIBRARY, LIBRARY_PARTS, NEEDS, ORDERS, PLAY, QUEUE, SEARCH, TOP
from .voice import log

VOICE, OUTSIDE = "voice", "outside"  # the two faces
AT_ONCE, BOARD, SLOW = "at once", "board", "slow"  # how a conversation goes on around a call: see above
MUTE_MAX_MIN = 7 * 24 * 60  # the longest timed mute of the microphone, in minutes


class Caller:
    """Who calls a capability: the voice model of a conversation, or a client of the bridge's MCP server."""

    def __init__(self, conversation=None, client=None):
        self.conversation = conversation  # the LiveConversation whose model is calling; None from outside
        self.client = client  # the client's name in the settings file; None for the voice model

    @property
    def face(self):
        return VOICE if self.conversation is not None else OUTSIDE

    def __str__(self):
        return "the voice model" if self.conversation is not None else str(self.client)


class Argument:
    """One argument of a capability: a string that has to be given, unless said otherwise. The voice model's
    functions have only such."""

    def __init__(self, description, kind="string", required=True, **more):
        self.description, self.kind, self.required, self.more = description, kind, required, more

    def schema(self):
        return {"type": self.kind, "description": self.description, **self.more}


def schema(arguments):
    """The JSON schema of a call's arguments."""
    return {"type": "object", "required": [name for name, argument in arguments.items() if argument.required],
            "properties": {name: argument.schema() for name, argument in arguments.items()}}


class Capability:
    def __init__(self, name, description, handler, arguments=None, *, pattern=AT_ONCE, voice=False, outside=False,
                 outside_description=None, outside_arguments=None, available=None, board=False, final=False):
        """arguments: {name: its description, or an Argument}. outside_description, outside_arguments: what a client
        outside is told instead, where the voice model's wording does not fit it. available: (bridge) -> whether it
        is there right now; always, when not given. board: from outside, refused while no board is connected.
        final: the voice model's last word in a conversation, after which it is never owed a turn."""
        def listed(given):
            return {key: value if isinstance(value, Argument) else Argument(value) for key, value in given.items()}

        self.name, self.description, self.handler = name, description, handler
        self.arguments = listed(arguments or {})
        self.pattern, self.voice, self.outside = pattern, voice, outside
        self.outside_description = outside_description or description
        self.outside_arguments = self.arguments if outside_arguments is None else listed(outside_arguments)
        self.available, self.board, self.final = available, board, final

    def function(self):
        """As the voice model is offered it: a function of xAI's realtime session."""
        return {"type": "function", "name": self.name, "description": self.description,
                "parameters": schema(self.arguments)}

    def tool(self):
        """As a client outside is offered it: a tool of the bridge's MCP server."""
        return {"name": self.name, "description": self.outside_description,
                "inputSchema": schema(self.outside_arguments)}


class Registry:
    """The speaker's capabilities, in the order they are offered."""

    def __init__(self, bridge, capabilities=None):
        self.bridge = bridge
        self.capabilities = list(CAPABILITIES if capabilities is None else capabilities)

    def offered(self, face):
        """{name: capability} of what `face` (VOICE or OUTSIDE) may call right now."""
        return {c.name: c for c in self.capabilities
                if (c.voice if face == VOICE else c.outside) and (c.available is None or c.available(self.bridge))}

    def functions(self):
        """The voice model's functions, for its session's `tools`."""
        return [capability.function() for capability in self.offered(VOICE).values()]

    def tools(self):
        """The tools of the bridge's MCP server."""
        return [capability.tool() for capability in self.offered(OUTSIDE).values()]

    def start(self, capability, caller, arguments):
        """Begins a call: the handler's answer, or what is to be awaited for it. For a caller that cannot wait and
        has to decide what happens meanwhile: LiveConversation.tool()."""
        return capability.handler(self.bridge, caller, arguments)

    async def call(self, name, arguments, caller):
        """Carries out a call for a caller that waits for the answer: always a dict, with "error" when it was not
        done. Never raises."""
        capability = self.offered(caller.face).get(name)
        if capability is None:
            return {"error": f"Unknown tool: {name}"}
        if capability.board and caller.conversation is None and self.bridge.link.ws is None:
            return {"error": "the speaker's board is not connected to the bridge"}
        try:
            answer = self.start(capability, caller, arguments)
            if inspect.isawaitable(answer):
                answer = await answer
        except Exception as e:  # noqa: BLE001 - whoever asked hears that it did not work
            log(f"ERROR in {name}: {type(e).__name__}: {e}", caller.conversation)
            return {"error": str(e)[:200] or type(e).__name__}
        return answer


# ------------------------------------------------------------ what the handlers share

def said(arguments, key):
    return str(arguments.get(key) or "").strip().lower()


def level(text):
    """A volume message for the board from "60", "+10" or "-10": {"value": 60} or {"delta": ±10}; None for anything
    else."""
    match = re.fullmatch(r"([+\-−]?)(\d{1,3})", str("" if text is None else text).replace(" ", ""))
    if not match:
        return None
    number = min(100, int(match[2]))
    return {"delta": -number if match[1] in ("-", "−") else number} if match[1] else {"value": number}


def minutes(arguments):
    """For how many minutes, from what was given; 0 (until unmuted) for what is not a time, "inf" too: the
    timer and the clock the log shows cannot take it. A week at most."""
    try:
        value = float(str(arguments.get("minutes") or 0).replace(",", "."))
    except ValueError:
        return 0.0
    return min(max(0.0, value), MUTE_MAX_MIN) if math.isfinite(value) else 0.0


def has_music(bridge):
    """Music plays from the bridge's machine to the board (music.py: there is a channel for it): set by the Bridge
    when it does. What needs the channel is offered by this: what plays now, the mute, the mix."""
    return bridge.link.music_line is not None


def music_can(*abilities):
    """(bridge) -> whether a music provider that is on can do any of these (providers.ABILITIES)."""
    return lambda bridge: any(bridge.music.can(ability) for ability in abilities)


def works_music(bridge):
    """Orders to what plays have somewhere to go: music can sound here, and a provider is on to take them."""
    return has_music(bridge) and bool(bridge.music.providers)


def has_wake_log(bridge):
    return bridge.wakelog is not None


def has_agent(bridge):
    return bridge.assistant.agent is not None  # whom the voice model hands work to (the package `agents`)


def no_agent(bridge):
    return bridge.assistant.agent is None


# ------------------------------------------------------------ the agent: the voice model's own, in a conversation

def asked(arguments):
    """What the model hands the agent: `request` or `message`, whichever of the two tools it called."""
    return str(arguments.get("request") or arguments.get("message") or "").strip()


def ask_agent(bridge, caller, arguments):
    conversation, text = caller.conversation, asked(arguments)
    if not text:
        return {"error": "No request given."}
    if conversation.working:
        return {"status": "busy", "note": "The task already running was not replaced and this request was not "
                                          "started. If it changes that task call steer_agent; otherwise wait "
                                          "for its result."}
    conversation.delegate(text)
    return {"status": "working"}


def steer_agent(bridge, caller, arguments):
    conversation, text = caller.conversation, asked(arguments)
    if not text:
        return {"error": "No change given."}
    if not conversation.working:
        # the task it means is over, its answer said: what the user adds to it is the next task, and the latest
        # of the conversation, which goes with every request, says what it adds to
        log("no task is running: the change is taken as a new task", conversation)
        conversation.delegate(text)
        return {"status": "working", "note": "The earlier task was already finished, so this was started as a "
                                             "new one."}
    # handed to the request under way, which goes on with what it has done; an agent that cannot take a change
    # gets the request anew with it (LiveConversation.hand_over)
    conversation.steer(text)
    return {"status": "steered"}


def cancel_agent(bridge, caller, arguments):
    conversation = caller.conversation
    if conversation.working:
        conversation.note("[The user cancelled the previous request while you were working on it]")
    conversation.drop_task("the user cancelled it")
    return {"status": "cancelled"}


def new_session(bridge, caller, arguments):
    conversation = caller.conversation
    stopped = conversation.working
    conversation.forget()
    also = str(arguments.get("also") or "").strip()
    return {"status": "new session", **({"note": "The task under way was stopped."} if stopped else {}),
            **({"now": f"Do what else the user asked for, unless you already have: {also}"} if also else {})}


# ------------------------------------------------------------ the conversation and the microphone

def end_conversation(bridge, caller, arguments):
    """The voice model ends its own conversation once its goodbye, which is being said, has been played. From
    outside it is the end command: after the answer in progress, or at once with `now`."""
    if caller.conversation is not None:
        caller.conversation.end_after_answer = "the model ended it"
        return {"status": "ending"}
    return bridge.answer_end(arguments.get("now") is True)[1]


async def mute_microphone(bridge, caller, arguments):
    """In a conversation the microphone goes off once what is being said has been said (`mute_after`: the
    conversation ends there, and a user who goes on talking first keeps it on). Muting at once would cut the very
    answer that says so: the board ends the conversation when it mutes. With nobody talking it goes off at once."""
    seconds = minutes(arguments) * 60
    if caller.conversation is not None:
        caller.conversation.mute_after = seconds
        return {"status": "the microphone goes off once your goodbye has been said"}
    conversation = bridge.talking()
    if conversation is not None and not conversation.failed:
        conversation.mute_after = seconds
        log(f"microphone: to be muted once the answer in progress has been said, as {caller} asked", conversation)
        return {"status": "the microphone goes off once the answer in progress has been said, unless the user "
                          "speaks again first"}
    return (await bridge.answer_mute(True, seconds or None))[1]


async def unmute_microphone(bridge, caller, arguments):
    return (await bridge.answer_mute(False))[1]


async def false_wake(bridge, caller, arguments):
    wake = await bridge.label_wake("false")
    if wake:
        caller.conversation.end_after_answer = "a false wake, the user said"
    return {"labelled": wake["id"]} if wake else {"error": "there is no wake to label"}


# ------------------------------------------------------------ the speaker itself

async def set_volume(bridge, caller, arguments):
    message = level(arguments.get("level"))
    if message is None:
        return {"error": "level is a volume from 0 to 100, or a change such as +10 or -10"}
    volume = await bridge.link.set_volume(message)
    return {"volume": volume} if volume is not None else {"error": "the speaker did not answer"}


async def say(bridge, caller, arguments):
    volume = arguments.get("volume")
    message = {} if volume is None or volume == "" else level(str(volume))
    if message is None:
        return {"error": "volume is 0 to 100, or a change from the speaker's volume such as -20 or +10"}
    log(f"say: asked by {caller}")
    return (await bridge.answer_say(str(arguments.get("text") or "").strip(), message.get("value"),
                                    message.get("delta")))[1]


async def speaker_status(bridge, caller, arguments):
    return await bridge.state()


async def console(bridge, caller, arguments):
    return (await bridge.answer_console(str(arguments.get("line") or "").strip()))[1]


async def list_wakes(bridge, caller, arguments):
    try:
        count = max(1, min(100, int(arguments.get("count") or 10)))
    except (TypeError, ValueError):
        return {"error": "count is a number"}
    status, answer = await bridge.answer_wakes(count)
    return {"wakes": answer} if status == 200 else answer


async def label_wake(bridge, caller, arguments):
    label = said(arguments, "label")
    if label not in ("false", "true", "none"):
        return {"error": "label is false, true or none"}
    return (await bridge.answer_wake_label(None if label == "none" else label,
                                           str(arguments.get("id") or "").strip() or None))[1]


# ------------------------------------------------------------ the music (music.py): one surface for both faces
#
# Seven tools, the same for the voice model and for a client outside, with no provider's name in them: what is found
# is labelled with its provider, and an id says by itself whose it is. Each is offered where it can come to
# something: by what the providers that are on can do, or by the channel to the board.

def number(value, default=None):
    """A whole number from what a model or a client gave (3, "3", 3.0), else `default`."""
    try:
        return int(float(str(value).strip().replace(",", ".")))
    except (ValueError, OverflowError):
        return default


def position(value):
    """Seconds into a track from 90, "90", "1:30" or "1:02:03"; None for anything else."""
    parts = str(value if value is not None else "").strip().replace(",", ".").split(":")
    try:
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + float(part)
    except ValueError:
        return None
    return seconds if len(parts) <= 3 and seconds >= 0 and seconds == seconds else None


def now_playing(bridge, caller, arguments):
    return bridge.music.now_playing()


def get_queue(bridge, caller, arguments):
    return bridge.music.queue()


def search_music(bridge, caller, arguments):
    query = " ".join(str(arguments.get("query") or "").split())
    if not query:
        return {"error": "query is what to look for: a title, an artist, or both"}
    given = arguments.get("kinds") or KINDS  # not said: every kind, and whoever asked picks
    names = given.replace(",", " ").split() if isinstance(given, str) else [str(kind) for kind in given]
    kinds = [{"song": "track"}.get(kind, kind) for kind in (name.strip().lower().rstrip("s") for name in names)]
    if not kinds or set(kinds) - set(KINDS):
        return {"error": f"kinds are any of {', '.join(KINDS)}"}
    return bridge.music.search(query, kinds, max(1, min(10, number(arguments.get("limit"), 3))))


def music_library(bridge, caller, arguments):
    what, of = said(arguments, "what"), str(arguments.get("id") or "").strip()
    if what not in LIBRARY_PARTS:
        return {"error": f"what is one of {', '.join(LIBRARY_PARTS)}"}
    if what == "items" and not of:
        return {"error": "items needs id: the id of the playlist, as playlists gave it"}
    # a period with anything but the two "top_…" is dropped, not refused: a model that adds one means no harm
    period = said(arguments, "period") if what in TOP else None
    return bridge.music.library(what, of or None, number(arguments.get("limit")), number(arguments.get("offset"), 0),
                                period or None)


def play_music(bridge, caller, arguments):
    wanted = str(arguments.get("id") or arguments.get("uri") or "").strip()  # "uri": as the argument was called before
    if not wanted:
        return {"error": "id is what to play, exactly as search_music or music_library gave it"}
    return bridge.music.control("queue" if said(arguments, "when") == "queue" else "play", wanted)


def music_control(bridge, caller, arguments):
    action = said(arguments, "action").replace(" ", "_")
    orders = [known for known in bridge.music.actions() if known in ORDERS or known in NEEDS]
    if action not in orders:
        return {"error": f"action is one of {', '.join(orders)}"}
    if action != "seek":
        return bridge.music.control(action)
    to = position(arguments.get("position"))
    if to is None:
        return {"error": "seek needs position: where in the track to go, in seconds from its start, or as 1:30"}
    return bridge.music.control("seek", value=to)


def mute_music(bridge, caller, arguments):
    action = {"on": "mute", "off": "unmute"}.get(said(arguments, "mute"))
    if action is None:
        return {"error": "mute is on or off"}
    return bridge.music.control(action)


async def music_settings(bridge, caller, arguments):
    """The five settings of the mix (and whether the music is muted); with any of them given, those are changed
    first: what GET and POST <path>/music-settings do."""
    from .music import checked  # music.py's own check of them, as its HTTP endpoint makes

    given = {name: value for name, value in arguments.items() if value is not None}
    if given:
        values, wrong = checked(given)
        if values is None:
            return {"error": wrong}
        log(f"music: settings changed by {caller}")
        await bridge.music.change(values)
    return bridge.music.values | {"muted": bridge.music.muted}


# ------------------------------------------------------------ the capabilities, in the order they are offered

CAPABILITIES = [
    # the agent's, offered when the bridge has one, and the conversation's own: the voice model only
    Capability("ask_agent",
               "Hand the user's request to the agent, which can act, look things up and use the user's data and "
               "memory. Returns at once; the agent works in the background and its answer is spoken to the user "
               "automatically.",
               ask_agent, voice=True, available=has_agent,
               arguments={"request": "The user's whole request restated completely: every name, number, constraint "
                                     "and correction they gave."}),
    Capability("steer_agent",
               "Change, extend or redirect the task the agent is already working on (\"actually make it Thursday\", "
               "\"also check the logs\") instead of starting a new one.",
               steer_agent, voice=True, available=has_agent,
               arguments={"message": "The user's change, restated completely."}),
    Capability("cancel_agent",
               "Stop the task the agent is working on, only when the user wants it stopped with nothing in its place.",
               cancel_agent, voice=True, available=has_agent),
    Capability("new_session",
               "Start over with a clean slate, only when the user asks for it: everything said so far, in this "
               "conversation and the earlier ones, is forgotten by you and by the agent, and a task under way is "
               "stopped. What the agent keeps in its long-term memory stays. The conversation goes on.",
               new_session, voice=True, available=has_agent,
               arguments={"also": "What else the user asked for in the same utterance, restated completely; empty "
                                  "when nothing. You get a turn to do it."}),
    # the same without an agent: the session is the bridge's own, and the model's memory of the talk goes with it
    Capability("new_session",
               "Start over with a clean slate, only when the user asks for it: everything said so far, in this "
               "conversation and the earlier ones, is forgotten by you. The conversation goes on.",
               new_session, voice=True, available=no_agent,
               arguments={"also": "What else the user asked for in the same utterance, restated completely; empty "
                                  "when nothing. You get a turn to do it."}),
    Capability("end_conversation",
               "Stop listening once your goodbye has been said. Call it in the same turn as a short goodbye, only when "
               "the user has made clear the conversation is over.",
               end_conversation, voice=True, outside=True, final=True,
               outside_description="End the conversation the speaker is in without waiting for silence: it stops "
                                   "listening once the answer in progress has been said. Call it when the user has "
                                   "made clear the conversation is over, with a short goodbye in the same answer. "
                                   "The answer says whether there was a conversation, and when it ends.",
               outside_arguments={"now": Argument("true to end it at once, cutting what is being said, as the stop "
                                                  "button does.", "boolean", required=False)}),
    # what the speaker does itself, at once, without the agent
    Capability("set_volume",
               "Change how loud the speaker is, right away. The volume goes from 0 to 100 in steps of half a "
               "decibel: 10 is a clear step louder or quieter.",
               set_volume, voice=True, outside=True, pattern=BOARD, board=True,
               arguments={"level": "The new volume, 0 to 100, or a change from the present one such as +10 or -10."}),
    Capability("mute_microphone",
               "Turn the microphone off, so that the speaker hears nothing, not even its wake word, until it is "
               "unmuted or the time is up. It goes off once your goodbye has been said.",
               mute_microphone, voice=True, outside=True, pattern=BOARD, board=True,
               arguments={"minutes": "For how many minutes; 0 for until someone unmutes it."},
               outside_description="Turn the speaker's microphone off, so that it hears nothing, not even its wake "
                                   "word, until it is unmuted or the time is up. While nobody is talking to the "
                                   "speaker it goes off at once. During a conversation it goes off once the answer "
                                   "in progress has been said, and the conversation ends there: say a short goodbye "
                                   "in the answer you are giving, and call this.",
               outside_arguments={"minutes": Argument("For how many minutes; 0 or nothing for until someone unmutes "
                                                      "it.", "number", required=False)}),
    Capability("unmute_microphone",
               "Turn the speaker's microphone back on, so that it hears its wake word again.",
               unmute_microphone, outside=True, board=True),
    Capability("false_wake",
               "The user says the speaker woke up by mistake, that nobody called it: marks the wake that "
               "started this conversation as false, for training the wake word, and stops listening once you "
               "have confirmed it in a few words.",
               false_wake, voice=True, pattern=BOARD, available=has_wake_log),
    Capability("say",
               "Say a text aloud on the speaker, in its own voice, on your own: a reminder, a timer that ran out, "
               "anything the user asked to be told later. It is said after any answer in progress, and the call "
               "returns once it has been heard. Not for answering a request that came from the speaker: that answer "
               "is spoken anyway.",
               say, outside=True, board=True,
               arguments={"text": "What to say, as plain spoken text, up to 2000 characters.",
                          "volume": Argument("Say it at this volume instead of the speaker's, which stays as it is: "
                                             "0 to 100, or a change from the speaker's volume such as -20 or +10. A "
                                             "low one at night or when asked to be quiet.", required=False)}),
    Capability("speaker_status",
               "What the speaker is doing now: whether its board is connected and with what firmware, the volume "
               "(0 to 100), whether the microphone is muted and until when, whether a conversation is on, and what "
               "music plays, as far as that is known.",
               speaker_status, outside=True),
    Capability("console",
               "Run one line on the console of the speaker's board and get what it printed, for example `status`, "
               "`config` or `ring brightness night 5 22:00` (the LED ring's brightness by day and by night). The "
               "board allows only a safe set of commands: nothing that pairs, erases or restarts it.",
               console, outside=True, board=True, arguments={"line": "The console line, up to 120 characters."}),
    Capability("list_wakes",
               "The latest wakes in the speaker's wake log, newest first, each with its id, time, score and label.",
               list_wakes, outside=True, available=has_wake_log,
               arguments={"count": Argument("How many, 1 to 100; 10 without it.", "integer", required=False)}),
    Capability("label_wake",
               "Label a wake in the speaker's wake log, which its wake word is trained on: false when the speaker "
               "woke up though nobody called it (the user says so), true for a real one, none to take a label off.",
               label_wake, outside=True, available=has_wake_log,
               arguments={"label": Argument("false, true or none.", enum=["false", "true", "none"]),
                          "id": Argument("The wake's id, as list_wakes gives it; the latest wake without it.",
                                         required=False)}),
    # the music: found and played by what the providers that are on can do, the rest by the channel to the board.
    # The wording was tuned by ear on a real speaker, as steps and without reasons: it is what makes a model search
    # first, ask for the kinds that were meant and few of them, play in the same turn and never make an id up
    Capability("now_playing",
               "What music the speaker is playing right now, as far as it is known: whether anything plays "
               "and for how long, the title, artist and album, how far into the track it is, the playlist "
               "and the program it comes from; or that a track is paused there (\"paused\": true), with "
               "nothing sounding. Where the player tells it, also what comes next: \"next\", the next few tracks, "
               "and \"queued\", how many there are after the current one. The answer has only what is known.",
               now_playing, voice=True, outside=True, pattern=SLOW, available=has_music),
    Capability("get_queue",
               "The whole queue of the music on this speaker, in the order it will play: what plays now, then every "
               "track after it with its title, artist and id (\"uri\"), up to 30 (it says when there are more). "
               "Tracks the user added to the queue come first (\"from\": \"queue\"), then the rest of the album or "
               "playlist that plays (\"from\": \"context\"), then what the player adds by itself once that is over "
               "(\"from\": \"autoplay\"). Not every player has a queue: the answer says when there is none.",
               get_queue, voice=True, outside=True, pattern=SLOW, available=music_can(QUEUE)),
    Capability("search_music",
               "Find music to play on this speaker, by name: a track, an album, an artist or a playlist. Ask for the "
               "kinds that were meant, and a limit of 3. The answer lists what was found, each with its id and the "
               "provider it is from. To play one, call play_music with its id in the same turn, without asking which "
               "of the results was meant unless they are really different things.",
               search_music, voice=True, outside=True, pattern=SLOW, available=music_can(SEARCH),
               arguments={"query": "What to look for: the title, the artist, or both (\"Get Lucky Daft Punk\").",
                          "kinds": "The kinds that were meant: track, album, artist or playlist; several with "
                                   "commas (track,album).",
                          "limit": Argument("How many of each kind, 1 to 10: 3, unless the user wants more to choose "
                                            "from.", "integer")}),
    Capability("music_library",
               "The user's own music: their playlists (what: playlists), their saved tracks (what: saved), the "
               "tracks of one of their playlists (what: items, with its id), what they played last (what: recent), "
               "or what they play most (what: top_tracks, top_artists). Only when the user asks for their own "
               "(\"мой плейлист …\", \"мои любимые\", \"что я слушал\", \"что я слушаю чаще всего\"); anything "
               "asked for by name is search_music. Everything in the answer has its id. To play, call play_music in "
               "the same turn: a playlist or an artist by its id; of several tracks the first with when now, the "
               "others with when queue.",
               music_library, voice=True, outside=True, pattern=SLOW, available=music_can(LIBRARY),
               arguments={"what": "One of: playlists, saved, items, recent, top_tracks, top_artists.",
                          "id": Argument("Only with items: the playlist's id, as playlists gave it.", required=False),
                          "period": Argument("Only with top_tracks and top_artists: month, half_year or year; "
                                             "half_year without it.", required=False),
                          "limit": Argument("How many, up to 50; without it 20, or 10 of recent and the top "
                                            "ones.", "integer", required=False),
                          "offset": Argument("How many to skip: to go on from where the last answer stopped.",
                                             "integer", required=False)}),
    Capability("play_music",
               "Play something on this speaker, or add it to the queue: a track, an album, an artist or a playlist, "
               "by its id. You get the id from search_music or music_library first; never make one up.",
               # also where music is only found (no receiver on this machine): the answer then says why it cannot
               # play, which a model with an id and no tool for it could not
               play_music, voice=True, outside=True, pattern=SLOW, available=music_can(PLAY, SEARCH, LIBRARY),
               arguments={"id": "The id, exactly as search_music or music_library gave it.",
                          "when": "now to play it at once, in place of what plays; queue to add a track after what "
                                  "plays."}),
    Capability("music_control",
               "Work the music the speaker is playing, at once: pause it, resume what was paused, stop it when the "
               "user is done with it, skip to the next track or go back to the previous one, turn shuffle on or "
               "off, repeat the track or the whole album or playlist, move to a position in the track. The answer "
               "says what came of it and which track it is now.",
               music_control, voice=True, outside=True, pattern=SLOW, available=works_music,
               arguments={"action": "One of: pause, resume, stop (the music is over: nothing stays paused), next, "
                                    "previous, shuffle_on, shuffle_off, repeat_one (this track again and again), "
                                    "repeat_all (the album or playlist), repeat_off, seek.",
                          "position": Argument("Only with seek: where in the track to go, in seconds from its start "
                                               "(90), or as 1:30. now_playing tells where it is now.",
                                               required=False)}),
    Capability("mute_music",
               "Silence the music without stopping it: it goes on playing, unheard, until it is unmuted, and your own "
               "voice is not affected. For \"выключи звук музыки\", \"приглуши совсем\"; not for pausing or "
               "stopping (music_control), and not the microphone (mute_microphone, which stops the speaker listening).",
               mute_music, voice=True, outside=True, pattern=SLOW, available=has_music,
               arguments={"mute": "on to silence the music, off to bring it back."}),
    Capability("music_settings",
               "How the music is mixed with the speaker's voice. Without arguments: the five settings as they are, "
               "and whether the music is muted. With any of them: those are changed, at once and for good.",
               music_settings, outside=True, available=has_music,
               arguments={
                   "duck": Argument("How many times quieter the music gets during a conversation, 1 to 100.",
                                    "number", required=False),
                   "attack": Argument("The ms it takes to go down, 0 to 5000.", "number", required=False),
                   "release": Argument("The ms it takes to come back, 0 to 10000.", "number", required=False),
                   "gain": Argument("Its level against the answers', in dB, -60 to 0.", "number", required=False),
                   "fade": Argument("The ms it takes to fade in at its start and out at its end, 0 to 2000.",
                                    "number", required=False)}),
]
