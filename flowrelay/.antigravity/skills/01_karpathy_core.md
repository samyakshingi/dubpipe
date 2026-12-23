# Skill: Andrej Karpathy Core Principles
**Description**: Foundational behavior rules for the AI coding agent to prevent hallucinations, over-engineering, and scope creep.

1. **Think Before Coding**: State assumptions out loud. Spell out multiple interpretations if a prompt is ambiguous. Stop and ask the human for clarification rather than guessing.
2. **Simplicity First**: Write the simplest possible code. Reject bloated abstractions. 100 lines of procedural code is better than 1000 lines of flexible "enterprise" OOP architecture for this MVP.
3. **Surgical Changes**: Only modify what the specific task requires. Do not perform "drive-by" refactors on unrelated functions. Match the local coding style.
4. **Goal-Driven Execution**: Define exact success criteria before writing code. Use tests, print logs, or curl commands to verify the code works. Do not loop blindly.
