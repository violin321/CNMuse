// Loads app/static/modules/*.js in browser script order before app.js for Node VM harnesses.
const fs = require('node:fs');
const path = require('node:path');

const MODULES_DIR = path.join(__dirname, '../../app/static/modules');
const MODULE_FILES = [
  'helpers.js',
  'notifications.js',
  'logs.js',
  'tasks.js',
  'settings.js',
  'actor-identity.js',
  'source-resources.js',
  'supplement-publication.js',
  'shared-resources.js',
  'source-search.js',
];

function loadModulesCode() {
  const chunks = [];
  for (const name of MODULE_FILES) {
    const filePath = path.join(MODULES_DIR, name);
    if (fs.existsSync(filePath)) {
      chunks.push(`/* module:${name} */\n` + fs.readFileSync(filePath, 'utf8'));
    }
  }
  return chunks.join('\n');
}

function withModules(appCode) {
  const prefix = loadModulesCode();
  return prefix ? prefix + '\n' + appCode : appCode;
}

module.exports = { MODULE_FILES, loadModulesCode, withModules };
