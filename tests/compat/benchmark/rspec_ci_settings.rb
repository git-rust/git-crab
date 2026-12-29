# frozen_string_literal: true

# Capture the original project helper's GraphQL document and decision.
# No RSpec examples or product services run in this transport control.
require_relative 'rspec_mr_pipelines'

class SettingFixture < QA::Resource::Project
  attr_reader :query

  def initialize(status, response)
    self.api_client = :fixture
    self.path_with_namespace = 'swap-lab/mr-pipelines'
    @response = InheritanceControl::Response.new(status, response)
  end

  def post(path, body)
    raise 'unexpected GraphQL request' unless path == '/graphql' && body.keys == [:query] && @query.nil?

    @query = body.fetch(:query)
    @response
  end
end

cases = [
  ['enabled', true, 200, { data: { projectCiCdSettingsUpdate: {
    ciCdSettings: { skipBranchPipelinesForMrs: true }, errors: []
  } } }],
  ['disabled', false, 200, { data: { projectCiCdSettingsUpdate: {
    ciCdSettings: { skipBranchPipelinesForMrs: false }, errors: []
  } } }],
  ['graphql', true, 200, { errors: [{ message: 'unsupported' }] }],
  ['operation', true, 200, { data: { projectCiCdSettingsUpdate: { errors: ['unsupported'] } } }],
  ['http', true, 400, {}],
  ['missing', true, 200, { data: { projectCiCdSettingsUpdate: { errors: [] } } }],
  ['opposite', true, 200, { data: { projectCiCdSettingsUpdate: {
    ciCdSettings: { skipBranchPipelinesForMrs: false }, errors: []
  } } }]
]

records = cases.map do |name, setting, code, body|
  project = SettingFixture.new(code, body)
  rejected = false
  begin
    project.change_skip_branch_pipelines_for_mrs(setting)
  rescue QA::Resource::Errors::ResourceUpdateFailedError
    rejected = true
  end

  { name: name, requested: setting, status: code, body: body, query: project.query, rejected: rejected }
end
puts JSON.generate(records)
