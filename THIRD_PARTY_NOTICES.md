# Third-party notices

## OpenCode edit matching logic

Source: `https://github.com/anomalyco/opencode`, `packages/opencode/src/tool/edit.ts`, commit `7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937`. Atlas ports only the unique-anchor variable-length matching strategy; it does not include copied OpenCode source files.

```text
MIT License

Copyright (c) 2025 opencode

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Atlas Engine V1 source ports

The following files adapt code from the pinned upstream revisions listed here. Their source headers name the exact source paths and license identifiers.

- `openai/codex` commit `6c0c6759d0617d7670826b61aca0a931bbb6db1f` — Apache-2.0; used by `core/atlas/kernel/{edit,exec,loop,model_call,plan,repair,state,subagents,tools}.py`.
- `zai-org/ZCode` commit `aac4755666d09fdcd70272fcf063c077a639015f` — Apache-2.0; used by `core/atlas/kernel/{context,edit,exec,loop,plan,prompt,state,subagents,tools}.py`.
- `deepseek-ai/deepseek-harness` commit `d743267388641bc76f17c45ce8b4c231aed1d32c` — MIT; used by `core/atlas/kernel/repair.py`.
- `OpenHands/software-agent-sdk` commit `c4b93299cf2b31c8b5d0b2c5a89965ccc5ff24f9` — MIT; used by `core/atlas/kernel/stuck.py`.

License texts are available in the pinned upstream `LICENSE` files: [Codex](https://github.com/openai/codex/blob/6c0c6759d0617d7670826b61aca0a931bbb6db1f/LICENSE), [ZCode](https://github.com/zai-org/ZCode/blob/aac4755666d09fdcd70272fcf063c077a639015f/LICENSE), [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness/blob/d743267388641bc76f17c45ce8b4c231aed1d32c/LICENSE), and [OpenHands SDK](https://github.com/OpenHands/software-agent-sdk/blob/c4b93299cf2b31c8b5d0b2c5a89965ccc5ff24f9/LICENSE).

## Hermes Agent

Source: `https://github.com/NousResearch/hermes-agent`, pinned through the Atlas fork at commit `aea969677c60a1bb72fe227fdfb98f196a2092cc`.

Vendored files (C5 model core, copied 2026-10-02 from the local checkout at commit
`e287231d7906bcce5bc373d20fb2e3e1e6427220`):

- `core/atlas/models/reasoning_effort.py` ← `agent/reasoning_effort.py` (verbatim copy, provenance header added).
- `core/atlas/models/models_dev.py` ← `agent/models_dev.py` (adapted: `requests` → `httpx` sync client, cache
  directory injected from `atlas.config`, `hermes_cli.config` / `hermes_constants` / `utils` helpers inlined,
  provider-plugin capability seam stubbed empty, `PROVIDER_TO_MODELS_DEV` extended with Atlas-only provider ids).

```text
MIT License

Copyright (c) 2025 Nous Research

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## ENGINE-V2-A: ZCode workflow behavior

Source: `https://github.com/zai-org/ZCode`, fixed commit `29628c9acdb81b703bbd4080c207a0e7ce5e276e`.
Adapted files: `scheduler/types.ts`, `scheduler/graph.ts`, `scheduler/prompts.ts`,
`scheduler/node-runner.ts`, `scheduler/events.ts`, `scheduler.ts`, `lifecycle.ts`,
`dynamic-workflow/engine/journal.ts`, `planner-expansion.ts`,
`collection-planner.ts`, and `collection-runtime.ts`. Copyright 2026 Z.AI Co., Ltd.
Licensed under Apache License 2.0.

## ENGINE-V2-A: OpenCode rewind behavior

Source: `https://github.com/anomalyco/opencode`, fixed commit
`055d95bb7e278c94baf06235a52cac79dd13ba67`; adapted from
`packages/opencode/src/snapshot/index.ts` and
`packages/opencode/src/session/revert.ts`. Copyright (c) 2025 opencode.
Licensed under the MIT License. The MIT license text is included in the
OpenCode section above.

## ENGINE-V2-A: OpenAI Codex rewind behavior

Source: `https://github.com/openai/codex`, fixed commit
`806d9732c974bc8a51b8317c1bd8985544fe627c`; adapted from
`codex-rs/git-utils/src/baseline.rs` and reviewed alongside
`codex-rs/git-utils/src/operations.rs`. Copyright 2025 OpenAI.
Licensed under Apache License 2.0. The upstream root NOTICE also lists
Copyright (c) 2016-2022 Florian Dehau and Copyright (c) 2023-2025 The Ratatui
Developers; those upstream NOTICE attributions are retained here for completeness.

## ENGINE-V2-A: Aider repository map behavior

Source: `https://github.com/Aider-AI/aider`, fixed commit
`5dc9490bb35f9729ef2c95d00a19ccd30c26339c`; adapted from `aider/repomap.py`
and its bundled Tree-sitter query definitions. The fixed source's `LICENSE.txt`
is Apache License 2.0; no separate named copyright holder or root NOTICE was
present in that source checkout.

## Apache License 2.0

The following Apache License 2.0 text applies to the ZCode, OpenAI Codex, and
Aider adaptations identified above.

```text
                                 Apache License
                           Version 2.0, January 2004
                        http://www.apache.org/licenses/

TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION

1. Definitions.

"License" shall mean the terms and conditions for use, reproduction, and
distribution as defined by Sections 1 through 9 of this document.

"Licensor" shall mean the copyright owner or entity authorized by the
copyright owner that is granting the License.

"Legal Entity" shall mean the union of the acting entity and all other
entities that control, are controlled by, or are under common control with
that entity. For the purposes of this definition, "control" means (i) the
power, direct or indirect, to cause the direction or management of such
entity, whether by contract or otherwise, or (ii) ownership of fifty percent
(50%) or more of the outstanding shares, or (iii) beneficial ownership of
such entity.

"You" (or "Your") shall mean an individual or Legal Entity exercising
permissions granted by this License.

"Source" form shall mean the preferred form for making modifications,
including but not limited to software source code, documentation source, and
configuration files.

"Object" form shall mean any form resulting from mechanical transformation
or translation of a Source form, including but not limited to compiled object
code, generated documentation, and conversions to other media types.

"Work" shall mean the work of authorship, whether in Source or Object form,
made available under the License, as indicated by a copyright notice that is
included in or attached to the work (an example is provided in the Appendix
below).

"Derivative Works" shall mean any work, whether in Source or Object form,
that is based on (or derived from) the Work and for which the editorial
revisions, annotations, elaborations, or other modifications represent, as a
whole, an original work of authorship. For the purposes of this License,
Derivative Works shall not include works that remain separable from, or
merely link (or bind by name) to the interfaces of, the Work and Derivative
Works thereof.

"Contribution" shall mean any work of authorship, including the original
version of the Work and any modifications or additions to that Work or
Derivative Works thereof, that is intentionally submitted to Licensor for
inclusion in the Work by the copyright owner or by an individual or Legal
Entity authorized to submit on behalf of the copyright owner. For the purposes
of this definition, "submitted" means any form of electronic, verbal, or
written communication sent to the Licensor or its representatives, including
but not limited to communication on electronic mailing lists, source code
control systems, and issue tracking systems that are managed by, or on behalf
of, the Licensor for the purpose of discussing and improving the Work, but
excluding communication that is conspicuously marked or otherwise designated
in writing by the copyright owner as "Not a Contribution."

"Contributor" shall mean Licensor and any individual or Legal Entity on
behalf of whom a Contribution has been received by Licensor and subsequently
incorporated within the Work.

2. Grant of Copyright License. Subject to the terms and conditions of this
License, each Contributor hereby grants to You a perpetual, worldwide,
non-exclusive, no-charge, royalty-free, irrevocable copyright license to
reproduce, prepare Derivative Works of, publicly display, publicly perform,
sublicense, and distribute the Work and such Derivative Works in Source or
Object form.

3. Grant of Patent License. Subject to the terms and conditions of this
License, each Contributor hereby grants to You a perpetual, worldwide,
non-exclusive, no-charge, royalty-free, irrevocable (except as stated in this
section) patent license to make, have made, use, offer to sell, sell, import,
and otherwise transfer the Work, where such license applies only to those
patent claims licensable by such Contributor that are necessarily infringed
by their Contribution(s) alone or by combination of their Contribution(s)
with the Work to which such Contribution(s) was submitted. If You institute
patent litigation against any entity (including a cross-claim or
counterclaim in a lawsuit) alleging that the Work or a Contribution
incorporated within the Work constitutes direct or contributory patent
infringement, then any patent licenses granted to You under this License for
that Work shall terminate as of the date such litigation is filed.

4. Redistribution. You may reproduce and distribute copies of the Work or
Derivative Works thereof in any medium, with or without modifications, and
in Source or Object form, provided that You meet the following conditions:

(a) You must give any other recipients of the Work or Derivative Works a copy
of this License; and

(b) You must cause any modified files to carry prominent notices stating
that You changed the files; and

(c) You must retain, in the Source form of any Derivative Works that You
distribute, all copyright, patent, trademark, and attribution notices from
the Source form of the Work, excluding those notices that do not pertain to
any part of the Derivative Works; and

(d) If the Work includes a "NOTICE" text file as part of its distribution,
then any Derivative Works that You distribute must include a readable copy of
the attribution notices contained within such NOTICE file, excluding those
notices that do not pertain to any part of the Derivative Works, in at least
one of the following places: within a NOTICE text file distributed as part
of the Derivative Works; within the Source form or documentation, if provided
along with the Derivative Works; or, within a display generated by the
Derivative Works, if and wherever such third-party notices normally appear.
The contents of the NOTICE file are for informational purposes only and do
not modify the License. You may add Your own attribution notices within
Derivative Works that You distribute, alongside or as an addendum to the
NOTICE text from the Work, provided that such additional attribution notices
cannot be construed as modifying the License.

You may add Your own copyright statement to Your modifications and may
provide additional or different license terms and conditions for use,
reproduction, or distribution of Your modifications, or for any such
Derivative Works as a whole, provided Your use, reproduction, and
distribution of the Work otherwise complies with the conditions stated in
this License.

5. Submission of Contributions. Unless You explicitly state otherwise, any
Contribution intentionally submitted for inclusion in the Work by You to the
Licensor shall be under the terms and conditions of this License, without
any additional terms or conditions. Notwithstanding the above, nothing herein
shall supersede or modify the terms of any separate license agreement you
may have executed with Licensor regarding such Contributions.

6. Trademarks. This License does not grant permission to use the trade names,
trademarks, service marks, or product names of the Licensor, except as
required for reasonable and customary use in describing the origin of the
Work and reproducing the content of the NOTICE file.

7. Disclaimer of Warranty. Unless required by applicable law or agreed to in
writing, Licensor provides the Work (and each Contributor provides its
Contributions) on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
KIND, either express or implied, including, without limitation, any warranties
or conditions of TITLE, NON-INFRINGEMENT, MERCHANTABILITY, or FITNESS FOR A
PARTICULAR PURPOSE. You are solely responsible for determining the
appropriateness of using or redistributing the Work and assume any risks
associated with Your exercise of permissions under this License.

8. Limitation of Liability. In no event and under no legal theory, whether
in tort (including negligence), contract, or otherwise, unless required by
applicable law (such as deliberate and grossly negligent acts) or agreed to
in writing, shall any Contributor be liable to You for damages, including
any direct, indirect, special, incidental, or consequential damages of any
character arising as a result of this License or out of the use or inability
to use the Work (including but not limited to damages for loss of goodwill,
work stoppage, computer failure or malfunction, or any and all other
commercial damages or losses), even if such Contributor has been advised of
the possibility of such damages.

9. Accepting Warranty or Additional Liability. While redistributing the Work
or Derivative Works thereof, You may choose to offer, and charge a fee for,
acceptance of support, warranty, indemnity, or other liability obligations
and/or rights consistent with this License. However, in accepting such
obligations, You may act only on Your own behalf and on Your sole
responsibility, not on behalf of any other Contributor, and only if You
agree to indemnify, defend, and hold each Contributor harmless for any
liability incurred by, or claims asserted against, such Contributor by
reason of your accepting any such warranty or additional liability.

END OF TERMS AND CONDITIONS

APPENDIX: How to apply the Apache License to your work.

To apply the Apache License to your work, attach the following boilerplate
notice, with the fields enclosed by brackets "[]" replaced with your own
identifying information. (Don't include the brackets!) The text should be
enclosed in the appropriate comment syntax for the file format. We also
recommend that a file or class name and description of purpose be included on
the same "printed page" as the copyright notice for easier identification
within third-party archives.

   Copyright [yyyy] [name of copyright owner]

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
```

## ENGINE-V2-A: ZCode workflow definition

Additional source adapted from
`apps/zcode-cli/packages/core/src/workflow/definition.ts` and validated against
`apps/zcode-cli/packages/contracts/src/workflow/index.ts` at fixed commit
`29628c9acdb81b703bbd4080c207a0e7ce5e276e`. Copyright 2026 Z.AI Co., Ltd.;
Apache License 2.0 as stated above.

## FEATURE-F1-A: ZCode sidebar interaction patterns

Adapted interaction patterns in `frontend/src/renderer/shell/Sidebar.tsx` and
`frontend/src/renderer/components/sidebar/ConversationDetails.tsx` from
`TaskListItemContextMenu.tsx`, `TaskActionMenuContent.tsx`,
`workspace-grouped-tasks/task-context-menu-content.tsx`,
`WorkspaceGroupedTasksSection.tsx`, and `TaskListItem.tsx` at fixed commit
`aac4755666d09fdcd70272fcf063c077a639015c`. Copyright 2026 Z.AI Co., Ltd.;
Apache License 2.0 as stated above. Atlas-specific API calls, statistics,
project actions, and search rendering are new implementations.
## FEATURE-F1-B: Conversation search UI

The conversation search bar and match navigation in
`frontend/src/renderer/components/conversation-search/ConversationSearch.tsx`
are adapted from `packages/app/src/session/timeline/search-controller.ts` and
`packages/app/src/session/timeline/search-bar.tsx` in
`anomalyco/opencode` at commit `7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937`.
Copyright (c) 2024-2026 OpenCode contributors; MIT License.
The source repository is available at https://github.com/anomalyco/opencode.

## Reasoning block (thinking display)

`frontend/src/renderer/components/ReasoningBlock.tsx` adapts the collapsed
trigger (sweeping label plus rolling latest line) from
`packages/ui/src/components/ai-elements/reasoning.tsx` in `zai-org/ZCode`
(Copyright 2026 Z.AI Co., Ltd.; itself derived from `vercel/ai-elements`,
Copyright 2023 Vercel, Inc.; Apache License 2.0 as stated above), and the
expanded follow-the-bottom panel from
`packages/ui/src/components/react/assistant-ui/elements/reasoning.tsx` in
`assistant-ui/assistant-ui` (Copyright (c) assistant-ui contributors; MIT License).

## A-TC-01: Sidebar session interactions

`frontend/src/renderer/shell/Sidebar.tsx` adapts task context-menu, grouped-task,
drag-and-drop, and status-row interaction patterns from `zai-org/ZCode` at commit
`aac4755666d09fdcd70272fcf063c077a639015c`, in
`packages/ui/src/TaskListItemContextMenu.tsx`,
`packages/ui/src/TaskActionMenuContent.tsx`,
`packages/ui/src/workspace-grouped-tasks/task-context-menu-content.tsx`, and
`packages/ui/src/workspace-grouped-tasks/WorkspaceGroupedTasksSection.tsx`.
Copyright 2026 Z.AI Co., Ltd.; Apache License 2.0 as stated above. Atlas API,
activity view, project filters, and keyboard/touch integration are Atlas changes.

## ZCode message-level Skill mention reference

Source: `https://github.com/zai-org/ZCode`, commit
`aac4755666d09fdcd70272fcf063c077a639015f`,
`packages/ui/src/mentions/mentionMarkdown.ts`. Atlas adapts the separation of
explicit `$skill` mentions from the conversation's enabled Skills and resolves
those names into a per-run request field. The provider-specific UI and Markdown
serialization are not copied.

```text
Apache License
Version 2.0, January 2004
http://www.apache.org/licenses/

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
```
## D-TC-04: Browser compatibility operations

`core/atlas/tools/browser_use_compat.py` adapts Browser RPC operation behavior
from `packages/plugin-browser/src/rpc.ts` in `anomalyco/opencode` at commit
`7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937`. The source is MIT licensed; its
full license text is included above under "OpenCode edit matching logic".
## D-TC-01: Filesystem and managed process compatibility

`core/atlas/tools/local_execution.py` adapts paged file reading, guarded write
scope, and exact replacement validation from `zai-org/ZCode` at commit
`aac4755666d09fdcd70272fcf063c077a639015f`, specifically
`apps/zcode-cli/packages/core/src/tool/handlers/read.ts`, `write.ts`, and
`edit.ts` (Copyright 2026 Z.AI Co., Ltd.; Apache License 2.0 as stated above).
Paged read behavior also follows `packages/core/src/tool/plugin/read.ts` in
`anomalyco/opencode` at commit `03cb9b9946e0baa027d7678b690f8f352eb9a2bc`
(Copyright (c) 2024-2026 OpenCode contributors; MIT License). Atlas's path
scope, range-byte mode, rollback-capable batch edits, and process aliases are
independent adaptations, not copied implementation code.

The next-run workspace handoff behavior in
`core/atlas/tools/workspace_workflows.py` follows the session/workspace
lifecycle contract in `packages/core/src/tool/plugin/opencode.ts` from
`anomalyco/opencode` at commit `03cb9b9946e0baa027d7678b690f8f352eb9a2bc`
(Copyright (c) 2024-2026 OpenCode contributors; MIT License). Atlas-specific
approval, metadata persistence, and clean-worktree restrictions remain Atlas
code.

## HPACK-58 security guidance patterns

`core/atlas/safety/code_security_guidance.py` adapts the 25 rule prompts and
trigger table from Anthropic's `claude-plugins-official` security-guidance hook
(`https://github.com/anthropics/claude-plugins-official`), Copyright (c)
Anthropic, PBC, licensed under the Apache License 2.0. Atlas rewrites the data
as native tables with no upstream telemetry, environment reads or I/O, gates
rules by file extension, and adds its own warn/block wiring.
