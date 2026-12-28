# frozen_string_literal: true

# Run the two pinned CLI examples through the upstream Git resource and
# repository. The transport is a disposable local repository with a fixed
# pre-receive decision. Never pass service credentials to the Git client.
require_relative 'rspec_inherited'

module QA
  module Runtime
    module Env
      def self.default_branch = 'main'
    end

    module Logger
      def self.debug(_message); end
    end
  end

  module Support
    module Repeater
      def repeat_until(**_options) = yield
    end

    module Run
      def self.prepend_mod_with(*, **); end
    end
  end
end

%w[scenario/actable support/run git/repository resource/repository/push].each do |name|
  require File.expand_path("qa/#{name}.rb")
end

module InheritanceControl
  class User
    def name = 'Fixture'
    def email = 'fixture@example.invalid'
    def git_repo_credential = nil
  end

  class Project
    def repository_http_location = self
    def uri = self
    def name = group.parent ? 'sub-groupd-project-to-test-user-access' : 'parent-group-project-to-test-user-access'
  end
end

module LocalPush
  def username=(name)
    raise 'unexpected fixture' unless name == 'fixture-user'
  end

  def password=(value)
    raise 'unexpected credential' unless value.nil?
  end

  def self.git(path, *args)
    output, status = Open3.capture2e('git', '-C', path, *args)
    raise 'fixture git failed' unless status.success?

    output
  end

  def self.setup(root, decision)
    seed = File.join(root, 'seed')
    remote = File.join(root, 'fixture.git')
    git(root, 'init', '-b', 'main', seed)
    File.write(File.join(seed, 'README.md'), 'Fixture')
    git(seed, 'add', 'README.md')
    git(seed, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-m', 'Initial')
    git(root, 'clone', '--bare', seed, remote)
    hook = File.join(remote, 'hooks', 'pre-receive')
    body = case decision
           when 'accepted' then 'exit 0'
           when 'denied' then "echo 'You are not allowed to push code to this project' >&2\nexit 1"
           when 'wrong_text' then "echo 'Other rejection' >&2\nexit 1"
           else raise 'unknown response'
           end
    File.write(hook, "#!/bin/sh\ncat >> received\n#{body}\n")
    File.chmod(0o700, hook)
    remote
  end

  def self.check(remote, push, base, allowed)
    branch = push.branch_name
    ref = "refs/heads/#{branch}"
    old, tip, received, extra = File.read(File.join(remote, 'received')).split
    raise 'unexpected push' unless old == '0' * 40 && tip&.match?(/\A[0-9a-f]{40}\z/) && received == ref && !extra
    raise 'base changed' unless git(remote, 'rev-parse', 'main').strip == base

    refs = git(remote, 'for-each-ref', '--format=%(refname)').split
    want = ['refs/heads/main']
    want << ref if allowed
    raise 'wrong receiver refs' unless refs.sort == want.sort
    return unless allowed

    raise 'wrong tip' unless git(remote, 'rev-parse', branch).strip == tip
    raise 'wrong parent' unless git(remote, 'rev-parse', "#{branch}^").strip == base
    raise 'wrong file' unless git(remote, 'show', "#{branch}:test.txt") == push.file_content
    raise 'wrong message' unless git(remote, 'log', '-1', '--format=%s', branch).strip == 'Add test.txt'
  end

  def self.exercise(push, actor)
    project = push.repository_http_uri
    parent = project.group.parent&.equal?(actor.group)
    reverse = actor.group.parent&.equal?(project.group)
    raise 'wrong membership' unless parent || reverse
    raise 'wrong payload' unless push.branch_name.match?(/\Anew_branch_[0-9a-f]{16}\z/) &&
      push.file_name == 'test.txt' && push.file_content == "# This is a test project named #{project.name}" &&
      push.commit_message == 'Add test.txt'

    mode = ENV.fetch('BENCHMARK_REPLY')
    allowed = (mode == 'reversed' ? reverse : parent) == true
    decision = allowed ? 'accepted' : (mode == 'message' ? 'wrong_text' : 'denied')
    Dir.mktmpdir do |root|
      # Upstream Repository invokes Git via a shell. Only simple fixture paths
      # are eligible and Git itself is restricted to the file transport.
      raise 'bad temporary path' unless root.match?(%r{\A/[a-zA-Z0-9_./-]+\z}) && ENV['GIT_ALLOW_PROTOCOL'] == 'file'

      remote = setup(root, decision)
      push.repository_http_uri = remote
      base = git(remote, 'rev-parse', 'main').strip
      error = nil
      begin
        push.fabricate!
      rescue QA::Support::Run::CommandError => e
        error = e
      end
      check(remote, push, base, allowed)
      raise 'inconsistent push outcome' unless error.nil? == allowed
      entry = RSpec.current_example.metadata
      raise 'duplicate push' if entry[:observed]

      entry[:observed] = { operation: 'push', membership: parent ? 'parent' : 'subgroup', decision: decision,
                           git_state_checked: true }
      raise error if error
    end
  end
end

QA::Git::Repository.prepend(LocalPush)

class QA::Resource::Repository::Push
  def self.fabricate!
    push = new
    yield push
    LocalPush.exercise(push, push.send(:user))
  end
end
