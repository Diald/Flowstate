# Codex brief: build the Flowstate product page

Use this brief to implement a small, polished product website for Flowstate and publish it with GitHub Pages. This is a marketing/information site, not the Flowstate application itself.

## Before implementation

1. Inspect the current repository and README so the page accurately reflects the product as it exists now.
2. Keep the existing React/Vite application and backend untouched unless a change is strictly needed to make the Pages site coexist.
3. Implement the website as a static site in `docs/` so GitHub Pages can publish it from the repository's `main` branch and `/docs` folder. Do not add a server, database, build framework, or paid dependency for the marketing site.
4. Do not publish, push, configure repository settings, or enable GitHub Pages. Prepare and test the files locally; a human will review and publish them.

## Product facts to communicate

Flowstate is a visual workflow studio for building, running, and inspecting connected AI/data-processing steps.

The current app includes:

- A visual node-and-edge editor.
- Input and Output nodes, a deterministic Mock LLM, a live Gemini LLM node, a bounded Agent, Conditions, bounded Loops, predefined Python transformations, and an HTTP Request node.
- Workflow saving, immutable workflow versions, run history, per-node execution details, and live run updates.
- Backend-side provider credentials. The frontend does not store provider API keys.
- A local-first setup: React/TypeScript frontend, FastAPI backend, and SQLite persistence.

Be precise about current limitations:

- The product is an early local/private-beta tool, not a generally available hosted SaaS.
- Live Gemini calls use a backend-configured key; users cannot bring their own keys in the current app. The Mock LLM needs no provider key and makes no external model call.
- HTTP and live Gemini/Agent operations contact external services when configured. Do not claim that every workflow runs offline or that workflow data never leaves the user's machine.
- SQLite and the in-process run worker are for one host/process; do not claim horizontal scaling, production-grade high availability, or multi-instance support.
- Do not imply billing, subscriptions, customer accounts, team collaboration, cloud hosting, scheduled workflows, arbitrary Python execution, or a public launch exists.

## Page goals and content

Create a clear single-page product introduction for prospective early users. A visitor should understand what Flowstate does, how a workflow runs, what is available today, and what is still experimental.

Suggested sections:

1. **Hero:** concise headline, one-sentence explanation, and a primary link to the repository or local setup instructions. Use a clearly marked placeholder if the repository URL is unknown; never invent a URL, signup form, email address, or waitlist.
2. **How it works:** show a simple visual example such as `Input → Mock LLM → Condition → Output`, explaining that connected nodes pass data through a workflow.
3. **What you can do:** visual editing, mock/live model steps, branching, bounded list processing, safe predefined transformations, optional HTTP requests, and run inspection.
4. **Built for transparency:** explain per-node inputs/outputs, execution logs, run history, and workflow versions without making unsupported security promises.
5. **Current status / beta note:** state plainly that this is an early local/private-beta project. Mention that live Gemini requires an operator-configured backend key and can incur provider charges; the mock node is keyless.
6. **Getting started:** link to the repository README and its local setup. Avoid promising a hosted demo unless a real URL is supplied.
7. **Footer:** repository link placeholder only if needed, project name, and a brief honest status note.

## Visual direction

- Aim for a calm, modern developer-tool landing page that feels related to the current Flowstate UI without copying the application screen.
- Use a prominent, legible sans-serif type scale, generous spacing, strong contrast, and a restrained dark palette with a subtle purple accent. The current UI's typography is small; do not repeat that problem.
- Create a lightweight workflow illustration using HTML/CSS and accessible text labels. Avoid screenshots that do not exist, stock imagery, or a complex animation.
- Make the layout responsive for mobile and desktop, and respect `prefers-reduced-motion`.
- Meet basic accessibility expectations: semantic headings/landmarks, visible keyboard focus, descriptive link text, sufficient contrast, and meaningful alt text (or decorative empty alt text).
- Prefer self-contained assets and styles. Do not rely on third-party analytics, trackers, hosted fonts, or runtime APIs.

## GitHub Pages publishing

- Use GitHub Pages-compatible static files in `docs/`.
- Add a GitHub Actions Pages workflow only if needed for reliable publishing from the `main` branch `/docs` source. Use least-privilege permissions and current, pinned action versions consistent with repository conventions.
- The site must work when hosted under a repository subpath (for example, `https://OWNER.github.io/REPOSITORY/`), not only at the domain root. Use relative asset paths.
- Do not modify the existing application deployment workflow or claim that publishing the marketing page deploys the Flowstate backend.
- Update the README with a short link/instruction for the Pages site only after implementation is complete. Do not change unrelated docs.

## Validation and final report

- Check links, responsive behavior, keyboard focus, and page content locally.
- Run any available HTML/static checks; do not install a framework just for this site.
- Report the files created/changed, what the visitor can learn, the local validation performed, and the remaining manual steps to enable GitHub Pages in repository settings.
- Clearly list any placeholder links or text that needs the owner's real URL/details.
