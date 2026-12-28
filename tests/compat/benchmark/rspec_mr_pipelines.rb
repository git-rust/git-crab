# frozen_string_literal: true

# Run unmodified QA bodies with immediate fixture observations. No jobs
# execute and the synthetic project transport never opens a connection.
require_relative 'rspec_inherited'
require 'active_support/core_ext/object/blank'
require 'digest'

module QA
  module Runtime
    module Logger
      def self.debug(_message); end
    end
  end

  module Support
    module API
      HTTP_STATUS_OK = 200
    end

    module Repeater
      WaitExceededError = Class.new(RuntimeError)
      RetriesExceededError = Class.new(RuntimeError)
      def repeat_until(raise_on_failure:, **)
        result = yield
        raise WaitExceededError, 'unmet synthetic wait' if !result && raise_on_failure

        result
      end
    end

    module Retrier
      def self.retry_until(**)
        yield || raise(Repeater::RetriesExceededError, 'synthetic attempt')
      end
    end
  end

  module Resource
    module Events
      module Project; end
    end
    module Integrations
      module Project; end
    end
    module Visibility; end
    module ApprovalConfiguration; end
    class Base
      def self.prepend_mod_with(*, **); end
      def self.attributes(*names) = attr_accessor(*names)
    end
  end
end

%w[resource/project support/waiter support/matchers/eventually_matcher].each do |name|
  require File.expand_path("qa/#{name}.rb")
end

module PipelineControl
  PUSH = 'push'
  MR = 'merge_request_event'
  MODE = ENV.fetch('BENCHMARK_REPLY')
  Response = InheritanceControl::Response

  class Project < QA::Resource::Project
    attr_reader :record

    def initialize
      self.id = 42
      self.path_with_namespace = 'fixture/mr-pipelines'
      self.api_client = :fixture
      @items = [{ id: 1, source: 'initial_fixture' }]
      @record = { skip: false, gate: false, sources: nil, status: nil, actions: [] }
      RSpec.current_example.metadata[:observed] = @record
    end

    def default_branch = 'main'

    def api_get_from(path)
      raise 'bad pipeline path' unless path == '/projects/fixture%2Fmr-pipelines/pipelines'

      Response.new(200, @items.reverse)
    end

    def post(path, body)
      expected = 'mutation { projectCiCdSettingsUpdate(input: { fullPath: "fixture/mr-pipelines" ' \
        'skipBranchPipelinesForMrs: true }) { ciCdSettings { skipBranchPipelinesForMrs } errors } }'
      raise 'unexpected settings mutation' unless path == '/graphql' && body.fetch(:query).split.join(' ') == expected

      record[:actions] << 'graphql'
      return Response.new(200, { errors: ['field unavailable'] }) if MODE == 'unsupported'

      record[:skip] = true
      Response.new(200, { data: { projectCiCdSettingsUpdate: {
        ciCdSettings: { skipBranchPipelinesForMrs: true }, errors: []
      } } })
    end

    def put(path, params)
      raise 'unexpected project settings' unless path == '/projects/42' &&
        params == { only_allow_merge_if_pipeline_succeeds: true }

      record[:actions] << 'require_success'
      record[:gate] = true
      Response.new(200, {})
    end

    def configure(yaml)
      record[:actions] << 'config'
      record[:yaml] = Digest::SHA256.hexdigest(yaml)
      @branch = yaml.include?('$CI_COMMIT_BRANCH')
      @mr = yaml.include?('$CI_MERGE_REQUEST_IID')
      @invalid = yaml.start_with?('invalid:')
    end

    def open(branch)
      raise 'bad source branch' unless branch.match?(/\Afeature-[0-9a-f]{16}\z/)

      record[:actions] << 'mr'
      @source = branch
      # Fixture rows satisfy the spec's minimum wait. They are never
      # treated as assertions about the real number of initial pipelines.
      add(PUSH) if @branch || !@mr
      add(MR) if @mr || @invalid || (record[:skip] && !@branch)
      self
    end

    def update(branch)
      raise 'changed source branch' unless @source == branch

      record[:actions] << 'update'
      sources = if record[:skip]
                  @branch && !@mr ? [] : [MR]
                elsif @invalid || (@branch && @mr)
                  [PUSH, MR]
                else
                  [@mr ? MR : PUSH]
                end
      if MODE == 'reversed'
        sources = case sources.length
                  when 0 then [PUSH]
                  when 1 then [PUSH, MR]
                  else [PUSH, PUSH]
                  end
      end
      record[:sources] = sources
      sources.each { |source| add(source) }
    end

    def add(source)
      @items << { id: @items.length + 1, source: source }
    end

    def wait_for_preparation
      record[:actions] << 'prepare'
    end

    def reload! = self

    def detailed_merge_status
      blocked = @branch && !@mr
      blocked = !blocked if MODE == 'reversed'
      record[:status] = if blocked
                          'ci_must_pass'
                        elsif MODE == 'completed'
                          'mergeable'
                        else
                          'ci_still_running'
                        end
    end
  end

  # Simulated time is synchronous. Preserve the upstream stability checks.
  def sleep(seconds)
    raise 'unexpected delay' unless seconds == 2

    seconds
  end

  def create(resource, **args)
    if resource == :project
      raise 'wrong fixture' unless args == { name: 'prevent-duplicate-mr-pipelines', initialize_with_readme: true }

      return Project.new
    end

    project = args.fetch(:project)
    if resource == :merge_request
      raise 'unexpected MR input' unless args.fetch(:target_new_branch) == false &&
        args.fetch(:file_name).match?(/\Ainitial-[0-9a-f]{16}\.txt\z/) && args.fetch(:file_content) == 'initial content'

      return project.open(args.fetch(:source_branch))
    end

    raise 'unknown resource' unless resource == :commit

    commit = QA::Resource::Repository::Commit.new
    args.each { |key, value| commit.public_send("#{key}=", value) }
    raise 'unexpected route' unless commit.api_post_path == '/projects/fixture%2Fmr-pipelines/repository/commits'

    body = commit.api_post_body
    action, extra = body.fetch(:actions)
    raise 'unexpected change' if extra || action.fetch(:action) != 'create'

    if action[:file_path] == '.gitlab-ci.yml'
      raise 'bad config commit' unless body[:branch] == 'main' && body[:commit_message] == 'Add .gitlab-ci.yml'

      project.configure(action.fetch(:content))
    else
      raise 'bad MR update' unless body[:commit_message] == 'Push to existing MR' &&
        action[:file_path].match?(/\Aupdate-[0-9a-f]{16}\.txt\z/) && action[:content] == 'updated content'

      project.update(body.fetch(:branch))
    end
  end
end

RSpec.configure { |config| config.include PipelineControl }

class PipelineResults
  RSpec::Core::Formatters.register self, :dump_summary

  def initialize(output)
    @output = output
  end

  def dump_summary(notification)
    raise 'execution required' if RSpec.configuration.dry_run?

    records = notification.examples.map do |example|
      result = example.execution_result
      inclusion = example.metadata.fetch(:shared_group_inclusion_backtrace, []).map do |entry|
        entry.inclusion_location.split(':in ').first.split(':').last.to_i
      end
      { id: example.id, line: example.metadata[:line_number], inclusion: inclusion, state: result.status,
        observed: example.metadata[:observed], failure: result.exception&.class&.name }
    end
    @output.puts JSON.generate(records)
  end
end
