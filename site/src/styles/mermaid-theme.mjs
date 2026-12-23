// Mermaid options for every diagram on the site. GitHub does not read this file: there, a
// diagram without its own config block follows the light or dark theme of GitHub. The diagrams
// with a light background box carry a config block, so their lines stay visible in dark.
const fontFamily = '"Segoe UI", Arial, sans-serif';

export const mermaidTheme = {
  fontFamily,
  themeVariables: {
    fontFamily,
    fontSize: '15px',
    primaryColor: '#f1f5f9',
    primaryBorderColor: '#334155',
    primaryTextColor: '#0f172a',
    lineColor: '#475569',
    clusterBkg: '#f8fafc',
    clusterBorder: '#94a3b8',
    edgeLabelBackground: '#ffffff',
    actorBkg: '#1e293b',
    actorBorder: '#0f172a',
    actorTextColor: '#f8fafc',
    actorLineColor: '#94a3b8',
    signalColor: '#334155',
    signalTextColor: '#0f172a',
    noteBkgColor: '#fffbeb',
    noteBorderColor: '#d97706',
    noteTextColor: '#451a03',
    labelBoxBkgColor: '#e2e8f0',
    labelBoxBorderColor: '#475569',
    labelTextColor: '#0f172a',
    loopTextColor: '#0f172a',
    sequenceNumberColor: '#ffffff',
  },
  // Natural width: a wide diagram scrolls inside its frame instead of shrinking (theme.css).
  flowchart: { useMaxWidth: false, curve: 'basis', nodeSpacing: 40, rankSpacing: 60, padding: 14 },
  sequence: { useMaxWidth: false, mirrorActors: false },
  er: { useMaxWidth: false },
};
