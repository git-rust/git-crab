# frozen_string_literal: true

require_relative 'rspec_parameters'

source = <<~'SPEC'
  module QA
    RSpec.describe 'Demo' do
      context 'by role' do
        where do
          { 'user' => { role: :guest }, 'admin' => { role: :owner } }
        end
        with_them do
          it 'reads a file' do
            raise 'never execute QA bodies'
          end
        end
      end
      context 'by project' do
        where(:case_name, :project) do
          'first' | 'sample'
        end
        with_them do
          it('reads a file') { raise 'never execute QA bodies' }
        end
      end
      context 'ordinary' do
        it('reads a file') { raise 'never execute QA bodies' }
      end
    end
  end
SPEC

rows = parse(source)
raise 'wrong order' unless rows.map { |r| r[:scoped_id] } == %w[1:1:1:1 1:1:2:1 1:2:1:1 1:3:1]
raise 'lost symbol' unless rows[1][:dataset][:values] == { 'role' => { symbol: 'owner' } }
raise 'lost string' unless rows[2][:dataset][:values] == { 'project' => 'sample' }
raise 'attached to ordinary example' if rows[3][:dataset]

[
  source.sub(':guest', 'user.role'),
  source.sub(':guest', '"#{user}"'),
  source.sub("'first' | 'sample'", "'first' | 'sample' | 'extra'"),
  source.sub(':case_name, :project', ':case_name, :case_name'),
  source.sub('with_them', 'include_examples'),
  source.sub('with_them', 'with_them(:conditional)'),
  source.sub("it 'reads a file'", "it 'extra' do end; it 'reads a file'"),
  source.sub("context 'by role' do", 'if enabled?')
].each do |changed|
  raise 'mutation missing' if changed == source

  begin
    parse(changed)
  rescue RuntimeError
    next
  end
  raise 'accepted ambiguous example'
end
puts 'QA table parser controls passed'
