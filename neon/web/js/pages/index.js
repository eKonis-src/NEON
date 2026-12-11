// Page registry. To add a page: create js/pages/<name>.js exporting a page object, then add it here.
// The side menu is built from pages that have `nav`, ordered by nav.order. See AGENTS.md.
import dashboard from './dashboard.js';
import tickets from './tickets.js';
import ticket from './ticket.js';
import releases from './releases.js';
import changes from './changes.js';
import activity from './activity.js';
import project from './project.js';

export default [dashboard, tickets, ticket, releases, changes, activity, project];
