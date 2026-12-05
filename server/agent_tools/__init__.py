"""Additional (non-workspace) tools for Whisper Studio, one submodule per
tool family:

    schemas:       the ``*_TOOL`` schema dicts + the ``AGENT_TOOLS`` list
    config_tools:  Config.get / Config.set
    skill_tools:   Skill.list
    mcp_tools:     McpResources.list / McpResources.read
    search_tools:  ToolSearch (progressive tool activation)
    spawn:         Agent / SendMessage.agent / ListAgents
    cross_session: ListSessions / SendMessage.session (between sessions,
                   not within one; see spawn's SendMessage.agent/ListAgents)

The package exposes the executors server/tool_router.py dispatches to and
the ``AGENT_TOOLS`` catalog list server/chat/tool_pool.py reads.
"""

from .config_tools import execute_config_get, execute_config_set  # noqa: F401
from .cross_session import (  # noqa: F401
    execute_list_sessions,
    execute_send_session_message,
)
from .mcp_tools import (  # noqa: F401
    execute_list_mcp_resources,
    execute_read_mcp_resource,
)
from .schemas import AGENT_TOOLS  # noqa: F401
from .search_tools import execute_tool_search  # noqa: F401
from .session_search_tool import execute_session_search  # noqa: F401
from .skill_manager import execute_skill_manage  # noqa: F401
from .skill_tools import execute_skill_list  # noqa: F401
from .spawn import (  # noqa: F401
    execute_list_agents,
    execute_send_message,
    execute_spawn_agent,
)
