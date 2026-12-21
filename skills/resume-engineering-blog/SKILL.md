---
name: resume-engineering-blog
description: Draft or review a portfolio or job-application engineering post that demonstrates a clear technical decision with evidence.
---

# Resume Engineering Blog

Help a hiring reader understand the problem, the author's decision under real constraints, and the evidence that supports it. Choose a central engineering contribution; related decisions can remain when they make that contribution clearer.

Use actual code, incident records, measurements, and current sources for claims. Distinguish observed results from calculations and inference. A small test or local example does not establish production capacity.

Keep details that explain a consequential trade-off, substantiate the decision, or prevent misunderstanding. Link incidental implementation detail instead of reproducing it. Diagrams and code should answer a reader's concrete question.

Structure the post around its argument and the requested format. Do not force a rejected alternative, a fixed opening length, a single diagram, a lesson-style ending, or another writing skill. Use additional guidance only when it addresses a specific evidence or writing problem.

For a review, identify the strongest engineering claim and the highest-impact omissions or distractions. For a draft or rewrite, return the finished article with verified facts and the author's voice intact. State material evidence gaps without repeating them in every section.

## Data Visualization

Use Python (for example, Matplotlib) for numerical charts and image-based comparison tables unless the user requests another method. Render labels, summary cards, annotations, and source notes in code as part of the same reproducible image; do not use generative images or manual image retouching for numerical evidence.

Preserve the source data and rendering script alongside the article so updated measurements can regenerate the visual. State units, source, measurement period, and relevant sample sizes; keep observed values separate from estimates and avoid axes or comparisons that overstate the result. Inspect the exported image for readable text, clipping, and consistency with the article's calculations. Use PNG when the publishing platform requires raster images.

This preference applies to data visuals, not every table or diagram. Keep ordinary decision tables in Markdown when clearer, and use Mermaid or other suitable tools for architecture, sequence, and state diagrams.
