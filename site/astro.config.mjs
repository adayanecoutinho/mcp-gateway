import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import mermaid from 'astro-mermaid';
import linksValidator from 'starlight-links-validator';
import { mermaidTheme } from './src/styles/mermaid-theme.mjs';

export default defineConfig({
  site: 'https://adayanecoutinho.github.io',
  base: '/mcp-gateway',
  integrations: [
    // Before Starlight: it has to turn the mermaid code blocks into diagrams first.
    // autoTheme off keeps one light theme, so a diagram looks the same in light and dark.
    mermaid({ theme: 'base', autoTheme: false, enableLog: false, mermaidConfig: mermaidTheme }),
    starlight({
      title: 'mcp-gateway',
      description: 'One login in front of several private MCP servers, with separate access rules for each AI client.',
      social: [
        { icon: 'github', label: 'GitHub', href: 'https://github.com/adayanecoutinho/mcp-gateway' },
      ],
      customCss: ['./src/styles/theme.css'],
      // Long code lines wrap, so no code block becomes a scroll area without a name.
      expressiveCode: { defaultProps: { wrap: true } },
      plugins: [linksValidator()],
      // The whole site. The pages are generated from the list in scripts/sync-content.mjs.
      sidebar: [{ label: 'Overview', slug: 'index' }, 'demo', 'architecture', 'decisions', 'quality'],
    }),
  ],
});
