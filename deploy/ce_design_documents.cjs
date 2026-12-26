/* Use the pinned Apollo operations and their imported fragments for issue #213. */
const { resolve } = require('node:path');
const { operationLoader } = require('../tests/compat/graphql_catalog.cjs');

const root = resolve(process.argv[2]);
const gql = require(resolve(root, 'node_modules/graphql'));
if (gql.version !== '16.11.0') throw new Error('Expected the CE GraphQL parser');
const read = operationLoader(gql, resolve(root, 'source'));
const dir = 'app/assets/javascripts/work_items/components/design_management/graphql/';
const list = read({ kind: 'query', name: 'getWorkItemDesignList', source: dir + 'design_collection.query.graphql' });
const upload = read({ kind: 'mutation', name: 'uploadWorkItemDesign', source: dir + 'upload_design.mutation.graphql' });
process.stdout.write(JSON.stringify({ list: list.query, upload: upload.query }));
