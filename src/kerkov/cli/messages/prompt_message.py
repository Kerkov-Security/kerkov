import asyncio
from typing import TYPE_CHECKING, Optional

from kerkov.cli.external_prompt_delegate import (
    ComposePromptResult,
    ExternalPromptDelegate,
    LoadPromptFromFileResult,
)
from kerkov.cli.messages.user_message import UserMessage

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI


class PromptMessage(UserMessage):

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self.external_prompt_delegate = ExternalPromptDelegate()

    async def execute(self, cli: "KerkovCLI") -> None:
        result: LoadPromptFromFileResult | ComposePromptResult
        if self.path:
            result = await asyncio.to_thread(
                self.external_prompt_delegate.load_prompt_from_file, self.path
            )
        else:
            result = await self.external_prompt_delegate.compose_prompt(
                cli.run_external_editor
            )

        if not result.success:
            cli.console.print(result.errorMessage, style="red", markup=False)
            return

        if not result.prompt:
            cli.console.print("Prompt was blank. Nothing sent.", style="dim")
            return

        cli.show_composed_message(result.prompt)
        await cli.get_response(result.prompt)
