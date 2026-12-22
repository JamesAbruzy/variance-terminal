// DOM ids that tie a TabList (Tabs.tsx) to its tab panel. Kept out of Tabs.tsx because React's
// fast refresh wants component files to export only components.

/** id of one tab button. */
export const tabDomId = (idBase: string, id: string) => `${idBase}-tab-${id}`;

/** id of the panel every tab controls (aria-controls). */
export const tabPanelDomId = (idBase: string) => `${idBase}-panel`;
