/**
 * Build-time feature flag for frozen attachment/document upload endpoints.
 * Must stay false until backend upload routes are explicitly unmounted-off and approved.
 */
export const UPLOADS_ENABLED = false as const;
